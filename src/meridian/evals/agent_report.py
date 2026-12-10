"""Turn eval records into results.json and a side-by-side markdown report."""

from __future__ import annotations

from meridian.evals.harness import ARCHITECTURES, aggregate
from meridian.evals.judge import CRITERIA

ROWS = [
    ("completion", "Runs completed"),
    ("abstained", "**Abstention** (no runbook exists, none named)"),
    ("false_abstention", "False abstention (runbook exists, none named; lower is better)"),
    ("severity", "Severity accuracy"),
    ("root_cause_service", "Root cause service accuracy"),
    ("root_cause_category", "Root cause category accuracy"),
    ("runbook", "Correct runbook (or correctly none)"),
    ("urgency", "Escalation urgency (paged iff should page)"),
    ("escalation", "Escalation correctness (urgency and team)"),
    ("cascade", "Cascade detection (one correct root cause)"),
    ("cascade_flagged", "Cascade flagged by Triage"),
    ("schema_final_valid", "Schema compliance (final output)"),
    ("schema_first_try", "Schema and grounding accepted first try"),
    ("refusal_handling", "Refusal handling"),
    ("format_constraints", "Customer text format constraints"),
]

MOCK_WARNING = (
    "> **MOCK RUN. These numbers are not measurements of Claude.** A keyword-level heuristic stood in for the\n"
    "> model and the judge. Latency is local compute, tokens are estimated from character counts and cost is\n"
    "> those estimates at list price. The run only shows that the harness works end to end."
)


def build_results(records: list[dict], meta: dict, retrieval: dict | None) -> dict:
    return {
        "meta": meta,
        "retrieval": retrieval,
        "architectures": {a: aggregate([r for r in records if r["architecture"] == a]) for a in ARCHITECTURES},
        "by_case": {
            case: {a: aggregate([r for r in records if r["architecture"] == a and r["case"] == case]) for a in ARCHITECTURES}
            for case in sorted({r["case"] for r in records})
        },
    }


def _rate(value: dict | None) -> str:
    return f"{value['rate']:.0%} ({value['passed']}/{value['n']})" if value else "n/a"


def _num(value, fmt: str) -> str:
    return "n/a" if value is None else format(value, fmt)


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    return [
        "| " + " | ".join(header) + " |",
        "|" + "---|" * len(header),
        *["| " + " | ".join(row) + " |" for row in rows],
        "",
    ]


def render(results: dict, records: list[dict]) -> str:
    meta, arch = results["meta"], results["architectures"]
    single, multi = arch["single"], arch["multi"]
    mock = meta["mode"] == "mock"
    lines = [f"# Meridian agent evaluation ({meta['mode']})", ""]
    if mock:
        lines += [MOCK_WARNING, ""]
    if meta.get("stopped_early"):
        lines += [f"> **Incomplete run:** {meta['stopped_early']}", ""]
    lines += [
        f"- Generated: {meta['generated_at']}",
        f"- Agent model: `{meta['model']}`; judge model: `{meta['judge_model'] or 'not run'}`",
        f"- Incidents: {meta['incidents']} of {meta['labelled']} labelled"
        + (" (sample balanced across case types, so not proportional to the full set)" if meta["incidents"] < meta["labelled"] else ""),
        "- Severity, paging and team labels are derived by rule (see `meridian/evals/labels.py`), not human-judged.",
        "- A failed run counts as wrong. Small denominators mean wide uncertainty.",
        "",
        "## Side by side",
        "",
    ]
    rows = [[label, _rate(single["metrics"][key]), _rate(multi["metrics"][key])] for key, label in ROWS]
    rows += [
        [label, _num(single[key], fmt), _num(multi[key], fmt)]
        for label, key, fmt in (
            ("Latency p50 (s)", "latency_p50_s", ".2f"),
            ("Latency p95 (s)", "latency_p95_s", ".2f"),
            ("Model calls per incident", "model_calls_mean", ".1f"),
            ("Tokens per incident", "tokens_mean", ",.0f"),
            ("Cost per incident (USD, agents only)", "cost_per_incident_usd", ".4f"),
        )
    ]
    lines += _table(["Metric", "Single agent", "Four agents"], rows)

    lines += ["## Comms quality (LLM judge, 1-5)", ""]
    if multi["judge"]:
        lines += _table(["Criterion", "Mean"], [[text, f"{multi['judge'][name]:.2f}"] for name, text in CRITERIA.items()])
        lines += [
            f"Judged {multi['judged']} update(s), {multi['judge_errors']} judge error(s), judge cost "
            f"${_num(multi['judge_cost_usd'], '.4f')}. The single agent writes no customer update, so there is "
            "nothing to compare.",
            "",
        ]
    else:
        lines += [f"No updates were scored ({multi['judge_errors']} judge error(s)).", ""]

    lines += ["## By case type", ""]
    lines += _table(
        ["Case", "n", "Root cause (single / multi)", "Runbook (single / multi)"],
        [
            [
                case,
                str(pair["single"]["runs"]),
                f"{_rate(pair['single']['metrics']['root_cause_service'])} / {_rate(pair['multi']['metrics']['root_cause_service'])}",
                f"{_rate(pair['single']['metrics']['runbook'])} / {_rate(pair['multi']['metrics']['runbook'])}",
            ]
            for case, pair in results["by_case"].items()
        ],
    )

    if results["retrieval"]:
        r = results["retrieval"]
        lines += ["## Retrieval (no model involved)", ""]
        lines += _table(
            ["Embedder", "n", "Hit@1", "recall@5", "precision@5", "MRR"],
            [[r["embedder"], str(r["n"]), f"{r['hit_at_1']:.3f}", f"{r['recall_at_5']:.3f}", f"{r['precision_at_5']:.3f}", f"{r['mrr']:.3f}"]],
        )
        lines += ["Each alert has one relevant runbook, so precision@5 cannot exceed 0.2.", ""]

    lines += ["## Where the architectures differ", ""]
    by_incident: dict[str, dict] = {}
    for record in records:
        by_incident.setdefault(record["incident_id"], {})[record["architecture"]] = record["scores"]
    differing = []
    for incident_id, pair in sorted(by_incident.items()):
        if len(pair) == 2:
            names = [n for n in pair["single"] if n in pair["multi"] and pair["single"][n] != pair["multi"][n]]
            if names:
                won = lambda a, b: ", ".join(n for n in names if pair[a][n] and not pair[b][n]) or "-"
                differing.append([incident_id, won("single", "multi"), won("multi", "single")])
    lines += (
        _table(["Incident", "True only for single", "True only for multi"], differing)
        if differing
        else ["No score differed.", ""]
    )

    failures = [
        [r["incident_id"], r["architecture"], f"{name}: {'; '.join(check['problems'])}".replace("|", "\\|")]
        for r in records
        for name, check in r["instructions"].items()
        if name != "schema" and check["passed"] is False
    ]
    if failures:
        lines += ["## Instruction-following failures", ""]
        lines += _table(["Incident", "Architecture", "Problem"], failures[:40])
        if len(failures) > 40:
            lines += [f"{len(failures) - 40} more in records.jsonl.", ""]
    return "\n".join(lines)
