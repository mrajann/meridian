"""SLOs on the agent itself, using the same burn-rate math as
`compute_error_budget` (meridian.slo).

- Task success: a bad event is a run (or one agent's part of it) that did not
  complete with valid output. Default target 99%.
- Quality non-regression: a bad event is a quality check that passed in the
  pinned baseline and fails now, on the same incident and architecture.
  Default target 95%. Improvements do not offset regressions.

Windows are wall-clock, ending at the newest recorded run, so a report over the
same history is reproducible. Agent traffic is bursty and sparse compared with
a service's: a long window with fewer than MIN_EVENTS says nothing and cannot
breach.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from meridian import slo
from meridian.observability.history import AGENT_CHECKS, DEFAULT_DIR, Mode, RunMetrics

TASK_SUCCESS_TARGET = 99.0
QUALITY_TARGET = 95.0
WINDOW_DAYS = 30
MIN_EVENTS = 10

Event = tuple[datetime, bool]  # (when, bad)


def evaluate(events: list[Event], target: float, as_of: datetime, window_days: int = WINDOW_DAYS) -> dict:
    budget = slo.error_budget_fraction(target)
    long_hours = {tier.long_window_hours for tier in slo.TIERS}

    def within(hours: float) -> list[bool]:
        start = as_of - timedelta(hours=hours)
        return [bad for when, bad in events if start < when <= as_of]

    def ratio(hours: float) -> float | None:
        bad = within(hours)
        if not bad or (hours in long_hours and len(bad) < MIN_EVENTS):
            return None
        return sum(bad) / len(bad)

    total = within(window_days * 24)
    result = {"target": target, "events": len(total), "bad": sum(total), "windows": [],
              "budget_remaining": None, "status": "insufficient_data"}
    if len(total) < MIN_EVENTS:
        return result
    result["windows"] = slo.evaluate_windows(ratio, budget, window_days)
    result["budget_remaining"] = 1.0 - slo.budget_consumed(sum(total) / len(total), budget)
    breached = {w["action"] for w in result["windows"] if w["breached"]}
    if "page" in breached:
        result["status"] = "page"
    elif "ticket" in breached:
        result["status"] = "ticket"
    else:
        result["status"] = "budget_exhausted" if result["budget_remaining"] <= 0 else "ok"
    return result


# ---------------------------------------------------------------- baseline


def baseline_path(directory: Path, mode: Mode) -> Path:
    return directory / mode / "baseline.json"


def pin_baseline(runs: list[RunMetrics], mode: Mode, directory: Path = DEFAULT_DIR, batch: str | None = None) -> dict:
    labelled = [r for r in runs if r.checks]
    if batch:
        labelled = [r for r in labelled if r.batch == batch]
    if not labelled:
        raise ValueError(f"no {mode} runs with quality checks" + (f" in batch '{batch}'" if batch else ""))
    batch = batch or labelled[-1].batch
    baseline = {
        "batch": batch,
        "pinned_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "checks": {f"{r.architecture}|{r.incident_id}": r.checks for r in labelled if r.batch == batch},
    }
    path = baseline_path(directory, mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(baseline, indent=1) + "\n")
    return baseline


def load_baseline(mode: Mode, directory: Path = DEFAULT_DIR) -> dict | None:
    path = baseline_path(directory, mode)
    return json.loads(path.read_text()) if path.exists() else None


def regressions(runs: list[RunMetrics], baseline: dict) -> list[dict]:
    """One entry per check that passed in the baseline and was measured again."""
    found = []
    for run in runs:
        if run.batch == baseline["batch"]:
            continue
        before = baseline["checks"].get(f"{run.architecture}|{run.incident_id}", {})
        for check, passed in before.items():
            if passed and check in run.checks:
                found.append({"at": run.recorded_at, "batch": run.batch, "architecture": run.architecture,
                              "incident_id": run.incident_id, "check": check, "bad": not run.checks[check]})
    return found


# --------------------------------------------------------------- all SLOs


def scopes(architecture: str) -> list[str]:
    return ["overall", *AGENT_CHECKS] if architecture == "multi" else ["overall"]


def evaluate_all(
    runs: list[RunMetrics],
    baseline: dict | None,
    *,
    success_target: float = TASK_SUCCESS_TARGET,
    quality_target: float = QUALITY_TARGET,
) -> list[dict]:
    rows = []
    compared = regressions(runs, baseline) if baseline else []
    for architecture in ("single", "multi"):
        mine = [r for r in runs if r.architecture == architecture]
        if not mine:
            continue
        as_of = mine[-1].recorded_at
        for scope in scopes(architecture):
            if scope == "overall":
                success = [(r.recorded_at, not r.success) for r in mine]
            else:
                success = [(r.recorded_at, not a.success) for r in mine for a in r.agents if a.agent == scope]
            quality = [
                (c["at"], c["bad"])
                for c in compared
                if c["architecture"] == architecture and (scope == "overall" or c["check"] in AGENT_CHECKS[scope])
            ]
            for name, events, target in (
                ("task_success", success, success_target),
                ("quality_non_regression", quality, quality_target),
            ):
                row = {"slo": name, "architecture": architecture, "scope": scope,
                       **evaluate(events, target, as_of)}
                if name == "quality_non_regression" and not baseline:
                    row["status"] = "no_baseline"
                rows.append(row)
    return rows
