"""Run the agent(s) on incidents.

    python -m meridian.agent list
    python -m meridian.agent run alert-cascade-feature-flags-9                       # single agent (increment 7)
    python -m meridian.agent run alert-cascade-feature-flags-9 --architecture multi  # four agents (increment 8)
    python -m meridian.agent compare --sample 5                                      # both, on the same incidents

Needs ANTHROPIC_API_KEY (see .env.example) and a built index
(python -m meridian.indexing build).
"""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from meridian.agent.client import AnthropicClient
from meridian.agent.loop import AgentConfig
from meridian.agent.session import IncidentSession, open_incidents
from meridian.config import settings

ARCHITECTURES = ("single", "multi")
DEFAULT_TRACE_DIR = Path("reports/traces")


def _list(args: argparse.Namespace) -> None:
    for incident_id in sorted(open_incidents(settings)):
        print(incident_id)


def _client(args: argparse.Namespace) -> AnthropicClient:
    return AnthropicClient(settings.anthropic_api_key, args.model or settings.anthropic_model)


def _print_trace(trace) -> None:
    runs = getattr(trace, "agents", None) or [trace]
    for run in runs:
        for turn in run.turns:
            calls = ", ".join(f"{c.name}{'!' if c.is_error else ''}" for c in turn.tool_calls) or "-"
            print(
                f"{run.agent:<12} turn {turn.index}: {turn.duration_ms:7.0f}ms  "
                f"in={turn.input_tokens:<6} out={turn.output_tokens:<5} {calls}"
            )
    reason = getattr(trace, "failure_reason", None)
    print(
        f"\n{trace.status}" + (f" ({reason})" if reason else "") + f": {trace.model_calls} model calls, {trace.tool_calls} tool calls "
        f"({trace.tool_errors} errors), {trace.input_tokens} in / {trace.output_tokens} out tokens, "
        f"{trace.duration_ms / 1000:.1f}s"
    )


def _run(args: argparse.Namespace) -> None:
    from meridian.multiagent.compare import run_architecture

    sessions = open_incidents(settings)
    if args.incident not in sessions:
        raise SystemExit(f"unknown incident '{args.incident}'; list them with: python -m meridian.agent list")
    session = sessions[args.incident]
    summary, trace = run_architecture(args.architecture, session, _client(args), max_iterations=args.max_iterations)

    _print_trace(trace)
    if summary.failure:
        print(f"failure: {summary.failure}")
    print(json.dumps({k: v for k, v in summary.__dict__.items() if v not in (None, [])}, indent=2))
    pages = session.ctx.pager.records
    if pages:
        print(f"\nsimulated pages: {[(p.rotation, p.severity) for p in pages]}")

    args.trace_dir.mkdir(parents=True, exist_ok=True)
    path = args.trace_dir / f"{args.incident}-{args.architecture}-{trace.run_id}.json"
    path.write_text(trace.model_dump_json(indent=2))
    _record(args, trace, f"cli-{trace.started_at:%Y%m%d-%H%M%S}")
    print(f"trace: {path}")
    raise SystemExit(0 if summary.status in ("completed", "partial") else 1)


def _record(args: argparse.Namespace, trace, batch: str) -> None:
    """Add the run to the SLO history. CLI runs always use the real model and
    have no labels, so they count towards task success, latency and cost only."""
    from meridian.observability import history

    directory = args.history_dir
    if directory is None:  # a redirected trace dir takes its history with it
        directory = history.DEFAULT_DIR if args.trace_dir == DEFAULT_TRACE_DIR else args.trace_dir / "observability"
    history.append(history.from_trace(trace, batch=batch, mode="live"), directory)


def _pick(sessions: dict[str, IncidentSession], args: argparse.Namespace) -> list[str]:
    if args.incidents:
        unknown = [i for i in args.incidents if i not in sessions]
        if unknown:
            raise SystemExit(f"unknown incident(s) {unknown}")
        return args.incidents
    ids = sorted(sessions)
    step = max(1, len(ids) // args.sample)
    return ids[::step][: args.sample]  # evenly spread over the sorted ids, so the same N every time


def _compare(args: argparse.Namespace) -> None:
    from meridian.multiagent.compare import as_dict, run_architecture, score

    sessions = open_incidents(settings)
    client = _client(args)
    chosen = _pick(sessions, args)
    rows: list[dict] = []
    batch = f"compare-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    for incident_id in chosen:
        for architecture in ARCHITECTURES:
            # a fresh session per run: each has its own telemetry and pager
            session = sessions[incident_id].fresh()
            summary, trace = run_architecture(architecture, session, client, max_iterations=args.max_iterations)
            rows.append(as_dict(summary, score(summary, session)))
            _record(args, trace, batch)
            args.trace_dir.mkdir(parents=True, exist_ok=True)
            (args.trace_dir / f"{incident_id}-{architecture}-{trace.run_id}.json").write_text(trace.model_dump_json(indent=2))
            print(f"{incident_id:<48} {architecture:<6} {summary.status:<9} cause={summary.root_cause_service} "
                  f"tokens={summary.input_tokens + summary.output_tokens} {summary.duration_ms / 1000:.1f}s", flush=True)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(rows, indent=2))
    print(f"\n{len(rows)} runs written to {args.out}")


# One of each situation worth showing: an ordinary incident, a cascade, a
# failure no runbook covers, and one that no metric reveals.
DEMO_INCIDENTS = (
    "alert-baseline-analytics-api-disk_full",
    "alert-cascade-postgres-primary-2",
    "alert-no-match-checkout-api-5xx_errors",
    "alert-vocab-chatbot-orchestrator-quality_degradation-5",
)


def _record_demo(args: argparse.Namespace) -> None:
    """Run incidents through the four-agent path and keep everything: the
    packet, simulated pages, cost and the full trace."""
    from meridian.multiagent.compare import execute

    sessions = open_incidents(settings)
    unknown = [i for i in args.incidents if i not in sessions]
    if unknown:
        raise SystemExit(f"unknown incident(s) {unknown}")
    client = _client(args)
    args.out.mkdir(parents=True, exist_ok=True)
    batch = f"demo-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    spent = 0.0
    for incident_id in args.incidents:
        if spent >= args.max_cost_usd:
            raise SystemExit(f"cost cap reached (${spent:.2f}); stopped before {incident_id}")
        session = sessions[incident_id].fresh()
        summary, trace, packet = execute("multi", session, client)
        record = {
            "incident_id": incident_id,
            "alert": {"title": session.alert.title, "services": session.alert.services, "body": session.alert.body},
            "summary": asdict(summary),
            "cost_usd": trace.cost_usd,
            "packet": packet.model_dump(mode="json") if packet else None,
            "pages": [asdict(p) for p in session.ctx.pager.records],
            "trace": trace.model_dump(mode="json"),
        }
        (args.out / f"{incident_id}.json").write_text(json.dumps(record, indent=2, default=str) + "\n")
        _record(args, trace, batch)
        spent += trace.cost_usd or 0.0
        cost = "unknown" if trace.cost_usd is None else f"${trace.cost_usd:.4f}"
        print(f"{incident_id}: {summary.status} cost={cost} {summary.duration_ms / 1000:.1f}s "
              f"{summary.failure or ''}", flush=True)
        if "api_error" in (summary.failure or ""):
            errors = [t.error for run in trace.agents for t in run.turns if t.error]
            raise SystemExit(f"stopping, the model call failed: {errors[0] if errors else summary.failure}")
    print(f"\ntotal cost ${spent:.4f}; wrote {args.out}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m meridian.agent", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list incident ids").set_defaults(func=_list)

    def common(p):
        p.add_argument("--model", default=None, help="override ANTHROPIC_MODEL")
        p.add_argument("--max-iterations", type=int, default=None, help=f"model-call cap per agent (default {AgentConfig.max_iterations} single, per-agent for multi)")
        p.add_argument("--trace-dir", type=Path, default=DEFAULT_TRACE_DIR)
        p.add_argument("--history-dir", type=Path, default=None, help="run history for the SLOs")

    run = sub.add_parser("run", help="investigate one incident")
    run.add_argument("incident")
    run.add_argument("--architecture", choices=ARCHITECTURES, default="single")
    common(run)
    run.set_defaults(func=_run)

    compare = sub.add_parser("compare", help="run both architectures on the same incidents")
    compare.add_argument("--incidents", nargs="+", default=None)
    compare.add_argument("--sample", type=int, default=5, help="how many incidents when --incidents is not given")
    compare.add_argument("--out", type=Path, default=Path("reports/architecture_comparison.json"))
    common(compare)
    compare.set_defaults(func=_compare)

    record = sub.add_parser("record", help="run the demo incidents through four agents and cache the traces")
    record.add_argument("--incidents", nargs="+", default=list(DEMO_INCIDENTS))
    record.add_argument("--out", type=Path, default=Path("data/demo_runs"))
    record.add_argument("--max-cost-usd", type=float, default=3.0)
    common(record)
    record.set_defaults(func=_record_demo)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
