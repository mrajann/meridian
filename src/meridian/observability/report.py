"""slo.md / slo.json: SLO status, then latency, tokens, cost and quality per
agent across runs."""

from __future__ import annotations

import json
from pathlib import Path

from meridian.evals.harness import percentile
from meridian.observability import slos
from meridian.observability.history import AGENT_CHECKS, DEFAULT_DIR, Mode, RunMetrics, load

TREND_BATCHES = 8


def _rate(passed: int, n: int) -> str:
    return f"{passed / n:.0%} ({passed}/{n})" if n else "n/a"


def _mean(values: list, fmt: str) -> str:
    return "n/a" if not values or None in values else format(sum(values) / len(values), fmt)


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    return ["| " + " | ".join(header) + " |", "|" + "---|" * len(header), *["| " + " | ".join(r) + " |" for r in rows], ""]


def _quality(runs: list[RunMetrics], names: tuple[str, ...] | None = None) -> str:
    values = [v for r in runs for k, v in r.checks.items() if names is None or k in names]
    return _rate(sum(values), len(values))


def _latest_batches(runs: list[RunMetrics]) -> list[str]:
    order = list(dict.fromkeys(r.batch for r in runs))  # runs are time-ordered
    return order[-TREND_BATCHES:]


def trend(runs: list[RunMetrics]) -> list[dict]:
    """Per batch, architecture and agent ("overall" is the whole run)."""
    rows = []
    for batch in _latest_batches(runs):
        for architecture in ("single", "multi"):
            mine = [r for r in runs if r.batch == batch and r.architecture == architecture]
            if not mine:
                continue
            names = list(dict.fromkeys(a.agent for r in mine for a in r.agents)) if architecture == "multi" else []
            for agent in ["overall", *names]:
                parts = [a for r in mine for a in r.agents if agent in ("overall", a.agent)]
                if agent == "overall":
                    units, ok = mine, sum(r.success for r in mine)
                    costs = [r.cost_usd for r in mine]
                    owned = None
                else:
                    units, ok = parts, sum(a.success for a in parts)
                    costs = [a.cost_usd for a in parts]
                    owned = AGENT_CHECKS.get(agent, ())
                seconds = [u.duration_ms / 1000 for u in units]
                calls = sum(a.tool_calls for a in parts)
                rows.append({
                    "batch": batch, "architecture": architecture, "agent": agent, "runs": len(units),
                    "model": ", ".join(sorted({r.model for r in mine})),
                    "prompts": ",".join(sorted({a.prompt_sha[:6] for a in parts})),
                    "success": _rate(ok, len(units)),
                    "quality": _quality(mine, owned),
                    "p50_s": percentile(seconds, 50), "p95_s": percentile(seconds, 95),
                    "model_s": sum(a.model_latency_ms for a in parts) / 1000 / len(units),
                    "tool_s": sum(a.tool_latency_ms for a in parts) / 1000 / len(units),
                    "tokens": sum(a.input_tokens + a.output_tokens for a in parts) / len(units),
                    "cost": _mean(costs, ".4f"),
                    "tool_errors": _rate(sum(a.tool_errors for a in parts), calls),
                })
    return rows


def _burn(windows: list[dict]) -> str:
    cells = []
    for w in windows:
        value = "-" if w["long_burn_rate"] is None else f"{w['long_burn_rate']:g}"
        cells.append(f"**{value}**" if w["breached"] else value)
    return " / ".join(cells) or "-"


def render(mode: Mode, runs: list[RunMetrics], rows: list[dict], baseline: dict | None) -> str:
    lines = [f"# Agent SLOs ({mode})", ""]
    if mode == "mock":
        lines += ["> **MOCK RUNS. Not measurements of Claude.** Latency is local compute, tokens are estimated.", ""]
    if not runs:
        return "\n".join(lines + ["No runs recorded yet.", ""])
    lines += [
        f"- Runs recorded: {len(runs)}, newest {runs[-1].recorded_at:%Y-%m-%d %H:%M UTC} (windows end there)",
        "- Quality baseline: " + (f"batch `{baseline['batch']}`" if baseline else
                                  f"none pinned (`python -m meridian.observability baseline --mode {mode}`)"),
        f"- A long window with fewer than {slos.MIN_EVENTS} events shows `-` and cannot breach.",
        "",
        "## Error budgets",
        "",
    ]
    lines += _table(
        ["SLO", "Architecture", "Scope", "Target", "Bad / events", "Budget left", "Burn (1h / 6h / 24h / 72h)", "Status"],
        [
            [r["slo"], r["architecture"], r["scope"], f"{r['target']:g}%", f"{r['bad']} / {r['events']}",
             "-" if r["budget_remaining"] is None else f"{r['budget_remaining']:.0%}", _burn(r["windows"]),
             r["status"].upper() if r["status"] in ("page", "ticket", "budget_exhausted") else r["status"]]
            for r in rows
        ],
    )

    if baseline:
        bad = [c for c in slos.regressions(runs, baseline) if c["bad"]]
        newest = runs[-1].batch
        current = [c for c in bad if c["batch"] == newest]
        lines += [f"## Regressions in the newest batch (`{newest}`)", ""]
        if current:
            lines += _table(["Incident", "Architecture", "Check"],
                            [[c["incident_id"], c["architecture"], c["check"]] for c in current[:30]])
            if len(current) > 30:
                lines += [f"{len(current) - 30} more.", ""]
        else:
            lines += ["None.", ""]

    lines += ["## Across runs", "",
              "Latency, tokens and cost are per run (`overall`) or per agent invocation. Quality is the share of "
              "that agent's checks that passed.", ""]
    lines += _table(
        ["Batch", "Arch", "Agent", "n", "Success", "Quality", "p50 s", "p95 s", "Model s", "Tool s", "Tokens",
         "Cost USD", "Tool errors", "Model", "Prompt"],
        [
            [t["batch"], t["architecture"], t["agent"], str(t["runs"]), t["success"], t["quality"],
             f"{t['p50_s']:.2f}", f"{t['p95_s']:.2f}", f"{t['model_s']:.2f}", f"{t['tool_s']:.2f}",
             f"{t['tokens']:,.0f}", t["cost"], t["tool_errors"], t["model"], t["prompts"]]
            for t in trend(runs)
        ],
    )
    return "\n".join(lines)


def write_report(
    mode: Mode,
    directory: Path = DEFAULT_DIR,
    *,
    success_target: float = slos.TASK_SUCCESS_TARGET,
    quality_target: float = slos.QUALITY_TARGET,
) -> tuple[Path, list[dict]]:
    runs = load(mode, directory)
    baseline = slos.load_baseline(mode, directory)
    rows = slos.evaluate_all(runs, baseline, success_target=success_target, quality_target=quality_target)
    out = directory / mode
    out.mkdir(parents=True, exist_ok=True)
    (out / "slo.md").write_text(render(mode, runs, rows, baseline))
    (out / "slo.json").write_text(json.dumps({"mode": mode, "slos": rows, "trend": trend(runs)}, indent=1) + "\n")
    return out / "slo.md", rows
