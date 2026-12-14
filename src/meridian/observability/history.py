"""One record per run, appended to <dir>/<mode>/history.jsonl.

Traces hold everything about a run; this keeps the part worth comparing across
runs (per-agent latency, tokens, cost and outcome, plus quality checks), small
enough to commit. Mock and live runs are kept in separate files and never
mixed: mock numbers are not measurements.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from meridian.agent.trace import PipelineTrace, RunTrace
from meridian.config import REPO_ROOT

DEFAULT_DIR = REPO_ROOT / "reports" / "observability"
Mode = Literal["mock", "live"]

# Which agent answers for which quality check. The single agent answers for all.
AGENT_CHECKS = {
    "triage": ("severity",),
    "investigator": ("root_cause_service", "root_cause_category", "runbook", "refusal"),
    "escalation": ("escalation",),
    "comms": ("format", "judge_impact_first", "judge_clarity", "judge_grounding", "judge_actionability",
              "judge_confidence"),
}
JUDGE_PASS_SCORE = 4


class AgentMetrics(BaseModel):
    agent: str
    success: bool
    failure_reason: str | None
    duration_ms: float
    model_latency_ms: float
    tool_latency_ms: float
    model_calls: int
    tool_calls: int
    tool_errors: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cost_usd: float | None
    prompt_sha: str


class RunMetrics(BaseModel):
    run_id: str
    batch: str  # one eval invocation, or one CLI run
    recorded_at: datetime
    mode: Mode
    architecture: Literal["single", "multi"]
    incident_id: str | None
    model: str
    success: bool  # completed with valid output
    duration_ms: float
    cost_usd: float | None
    checks: dict[str, bool]  # quality against labels; empty when there are none
    agents: list[AgentMetrics]


def from_trace(
    trace: RunTrace | PipelineTrace,
    *,
    batch: str,
    mode: Mode,
    checks: dict[str, bool] | None = None,
    success: bool | None = None,
    price_model: str | None = None,
) -> RunMetrics:
    multi = isinstance(trace, PipelineTrace)
    runs = trace.agents if multi else [trace]
    agents = [
        AgentMetrics(
            agent=r.agent,
            success=r.status == "completed",
            failure_reason=r.failure_reason,
            cost_usd=r.cost_at(price_model or r.model),
            prompt_sha=r.system_prompt_sha,
            **{
                name: getattr(r, name)
                for name in ("duration_ms", "model_latency_ms", "tool_latency_ms", "model_calls", "tool_calls",
                             "tool_errors", "input_tokens", "output_tokens", "cache_read_tokens",
                             "cache_creation_tokens")
            },
        )
        for r in runs
    ]
    costs = [a.cost_usd for a in agents]
    return RunMetrics(
        run_id=trace.run_id,
        batch=batch,
        recorded_at=trace.started_at,
        mode=mode,
        architecture="multi" if multi else "single",
        incident_id=trace.incident_id,
        model=trace.model,  # what actually ran; price_model only prices it
        success=trace.status == "completed" if success is None else success,
        duration_ms=trace.duration_ms,
        cost_usd=None if None in costs else sum(costs),
        checks=checks or {},
        agents=agents,
    )


def checks_from_eval_record(record: dict) -> dict[str, bool]:
    """The pass/fail quality checks in one eval record."""
    checks = {
        name: record["scores"][name]
        for name in ("severity", "root_cause_service", "root_cause_category", "runbook", "escalation")
    }
    refusal = record["instructions"]["refusal"]
    if refusal["applicable"]:
        checks["refusal"] = refusal["passed"]
    if "format" in record["instructions"]:
        checks["format"] = record["instructions"]["format"]["passed"]
    judged = (record["judge"] or {}).get("scores")
    if judged:
        checks.update({f"judge_{name}": score >= JUDGE_PASS_SCORE for name, score in judged.items()})
    return checks


def history_path(directory: Path, mode: Mode) -> Path:
    return directory / mode / "history.jsonl"


def append(run: RunMetrics, directory: Path = DEFAULT_DIR) -> None:
    path = history_path(directory, run.mode)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as log:
        log.write(run.model_dump_json() + "\n")


def load(mode: Mode, directory: Path = DEFAULT_DIR) -> list[RunMetrics]:
    path = history_path(directory, mode)
    if not path.exists():
        return []
    runs = {}
    for line in path.read_text().splitlines():
        if line.strip():
            run = RunMetrics.model_validate_json(line)
            runs[run.run_id] = run
    return sorted(runs.values(), key=lambda r: r.recorded_at)
