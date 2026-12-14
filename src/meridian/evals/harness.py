"""Run both architectures over the labelled eval set and score every run.

Mock and live runs go through exactly this code; they differ only in which
ModelClient is passed in. Each record is appended to records.jsonl as soon as
it exists, so an interrupted (paid) run keeps what it measured.
"""

from __future__ import annotations

import json
import statistics
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from meridian.agent.client import ModelClient, Usage
from meridian.agent.session import IncidentSession
from meridian.evals import checks
from meridian.evals.judge import CRITERIA, judge_update
from meridian.pricing import cost_usd
from meridian.multiagent.compare import execute

ARCHITECTURES = ("single", "multi")


class EvalAborted(RuntimeError):
    pass


def pick_cases(labels: dict[str, dict], sample: int) -> list[str]:
    """All incidents (sample <= 0), or `sample` of them taken round-robin
    across the case types so rare ones are represented. Deterministic. The
    sample is therefore NOT proportional to the full set."""
    if sample <= 0 or sample >= len(labels):
        return sorted(labels)
    groups: dict[str, list[str]] = {}
    for incident_id in sorted(labels):
        groups.setdefault(labels[incident_id]["case"], []).append(incident_id)
    for name, ids in groups.items():  # spread each group's picks across it
        step = max(1, len(ids) // (sample // len(groups) + 1))
        groups[name] = ids[::step] + [i for n, i in enumerate(ids) if n % step]
    picked, depth = [], 0
    while len(picked) < sample:
        for name in sorted(groups):
            if depth < len(groups[name]) and len(picked) < sample:
                picked.append(groups[name][depth])
        depth += 1
    return sorted(picked)


def score_run(label: dict, session: IncidentSession, summary, trace, output) -> dict:
    truth = label["ground_truth"]
    pages = session.ctx.pager.records
    paged = bool(pages)
    finished = summary.status in ("completed", "partial")
    scores = {
        # A failed run counts against every metric: it did not give the answer.
        "severity": summary.severity == truth["severity"],
        "root_cause_service": summary.root_cause_service == truth["root_cause_service"],
        "root_cause_category": summary.root_cause_category == truth["root_cause_category"],
        "urgency": finished and paged == truth["should_page"],
        "escalation": finished
        and paged == truth["should_page"]
        and (not paged or all(p.team == truth["escalation_team"] for p in pages)),
        "runbook": finished and summary.matching_runbook == truth["correct_runbook"],
    }
    if label["case"] == "cascading_failure":
        scores["cascade"] = scores["root_cause_service"]
        if summary.architecture == "multi":
            scores["cascade_flagged"] = output is not None and output.triage.cascade
    if not truth["has_matching_runbook"]:
        scores["abstained"] = finished and summary.matching_runbook is None
    else:
        scores["false_abstention"] = finished and summary.matching_runbook is None

    instructions = {
        "schema": checks.schema_compliance(trace, output),
        "refusal": checks.refusal_handling(output, truth["has_matching_runbook"]),
    }
    if summary.architecture == "multi":
        update = output.customer_update if output is not None else None
        instructions["format"] = checks.format_constraints(update, session.catalog)
    return {"scores": scores, "instructions": instructions}


def _cost(model: str, trace) -> float | None:
    runs = getattr(trace, "agents", None) or [trace]
    turns = [t for run in runs for t in run.turns]
    return cost_usd(
        model,
        trace.input_tokens,
        trace.output_tokens,
        sum(t.cache_read_tokens for t in turns),
        sum(t.cache_creation_tokens for t in turns),
    )


def run_eval(
    sessions: dict[str, IncidentSession],
    labels: dict[str, dict],
    incident_ids: list[str],
    *,
    client: Callable[[], ModelClient],
    judge: Callable[[], ModelClient] | None,
    price_model: str,
    judge_price_model: str,
    out_dir: Path,
    max_cost_usd: float | None = None,
    progress: Callable[[str], None] = print,
    on_run: Callable[[dict, object], None] | None = None,
) -> tuple[list[dict], str | None]:
    """Returns (records, reason the run stopped early or None)."""
    unknown = [i for i in incident_ids if i not in sessions or i not in labels]
    if unknown:
        raise EvalAborted(f"no corpus alert or no label for {unknown}")
    traces = out_dir / "traces"
    traces.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    spent = 0.0
    with (out_dir / "records.jsonl").open("w") as log:
        for incident_id in incident_ids:
            for architecture in ARCHITECTURES:
                if max_cost_usd and spent >= max_cost_usd:
                    return records, f"cost cap reached (${spent:.2f} >= ${max_cost_usd:.2f})"
                session = sessions[incident_id].fresh()
                summary, trace, output = execute(architecture, session, client())
                (traces / f"{incident_id}-{architecture}.json").write_text(trace.model_dump_json(indent=2))

                record = {
                    "incident_id": incident_id,
                    "case": labels[incident_id]["case"],
                    "architecture": architecture,
                    "summary": asdict(summary),
                    "cost_usd": _cost(price_model, trace),
                    **score_run(labels[incident_id], session, summary, trace, output),
                    "judge": None,
                }
                if judge and architecture == "multi" and output is not None and output.customer_update:
                    scores, usage, error = judge_update(judge(), output, trace)
                    record["judge"] = {
                        "scores": {k: getattr(scores, k).score for k in CRITERIA} if scores else None,
                        "reasons": {k: getattr(scores, k).reason for k in CRITERIA} if scores else None,
                        "error": error,
                        "cost_usd": _judge_cost(judge_price_model, usage),
                    }
                spent += (record["cost_usd"] or 0) + ((record["judge"] or {}).get("cost_usd") or 0)
                records.append(record)
                log.write(json.dumps(record) + "\n")
                log.flush()
                if on_run:
                    on_run(record, trace)
                progress(
                    f"{incident_id:<52} {architecture:<6} {summary.status:<9} "
                    f"cause={summary.root_cause_service} {summary.duration_ms / 1000:.1f}s"
                )
                if len(records) == 1 and summary.status == "failed" and "api_error" in (summary.failure or ""):
                    errors = [t.error for run in (getattr(trace, "agents", None) or [trace]) for t in run.turns if t.error]
                    raise EvalAborted(f"the first run could not reach the model: {errors[0] if errors else summary.failure}")
    return records, None


def _judge_cost(model: str, usage: Usage) -> float | None:
    return cost_usd(
        model, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens, usage.cache_creation_tokens
    )


# ------------------------------------------------------------- aggregation


def percentile(values: list[float], q: float) -> float | None:
    """Linear interpolation between the closest ranks."""
    if not values:
        return None
    if len(values) == 1:
        return values[0]
    return statistics.quantiles(values, n=100, method="inclusive")[int(q) - 1]


def _ratio(flags: list[bool]) -> dict | None:
    return {"passed": sum(flags), "n": len(flags), "rate": sum(flags) / len(flags)} if flags else None


def aggregate(records: list[dict]) -> dict:
    """Metrics for one architecture's records. None means not applicable."""
    def score(name):
        return _ratio([r["scores"][name] for r in records if name in r["scores"]])

    metrics = {
        "completion": _ratio([r["summary"]["status"] == "completed" for r in records]),
        **{
            name: score(name)
            for name in (
                "severity", "root_cause_service", "root_cause_category", "runbook", "urgency", "escalation",
                "cascade", "cascade_flagged", "abstained", "false_abstention",
            )
        },
        "schema_final_valid": _ratio([r["instructions"]["schema"]["final_output_valid"] for r in records]),
        "schema_first_try": _ratio([r["instructions"]["schema"]["accepted_first_try"] for r in records]),
        "refusal_handling": _ratio(
            [r["instructions"]["refusal"]["passed"] for r in records if r["instructions"]["refusal"]["applicable"]]
        ),
        "format_constraints": _ratio(
            [r["instructions"]["format"]["passed"] for r in records if "format" in r["instructions"]]
        ),
    }
    latency = [r["summary"]["duration_ms"] / 1000 for r in records]
    costs = [r["cost_usd"] for r in records]
    judged = [r["judge"] for r in records if r["judge"]]
    scored = [j["scores"] for j in judged if j["scores"]]
    judge_costs = [j["cost_usd"] for j in judged]
    return {
        "runs": len(records),
        "metrics": metrics,
        "latency_p50_s": percentile(latency, 50),
        "latency_p95_s": percentile(latency, 95),
        "model_calls_mean": statistics.mean(r["summary"]["model_calls"] for r in records) if records else None,
        "tokens_mean": statistics.mean(r["summary"]["input_tokens"] + r["summary"]["output_tokens"] for r in records)
        if records
        else None,
        "cost_per_incident_usd": statistics.mean(costs) if costs and None not in costs else None,
        "judge": {name: statistics.mean(s[name] for s in scored) for name in CRITERIA} if scored else None,
        "judged": len(scored),
        "judge_errors": len(judged) - len(scored),
        "judge_cost_usd": sum(judge_costs) if judge_costs and None not in judge_costs else None,
    }
