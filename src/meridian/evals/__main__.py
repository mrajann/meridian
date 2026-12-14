"""Run evals and write the reports.

    python -m meridian.evals retrieval                    # retrieval quality; no model
    python -m meridian.evals agents                       # both architectures, MOCK model, no API calls
    python -m meridian.evals agents --live                # the real thing: calls the API and costs money
    python -m meridian.evals agents --live --sample 0     # every labelled incident
    python -m meridian.evals labels                       # rebuild data/eval/labels.json

A live run needs ANTHROPIC_API_KEY and a built index.
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from meridian.agent.client import AnthropicClient
from meridian.agent.session import open_incidents
from meridian.catalog import load_catalog
from meridian.config import settings
from meridian.corpus import load_corpus
from meridian.evals.agent_report import build_results, render
from meridian.evals.harness import EvalAborted, pick_cases, run_eval
from meridian.evals.judge import DEFAULT_JUDGE_MODEL
from meridian.evals.labels import LABELS_PATH, build_labels, load_labels, write_labels
from meridian.evals.mock import MockModel
from meridian.observability import history
from meridian.observability.report import write_report
from meridian.pricing import PRICES
from meridian.evals.report import render_markdown
from meridian.evals.retrieval import DEFAULT_K, evaluate_mode, evaluate_retrieval
from meridian.indexing.embeddings import get_embedder
from meridian.indexing.store import VectorIndex
from meridian.retrieval import Retriever

DEFAULT_REPORT_PATH = Path("reports/retrieval_eval.md")
DEFAULT_LIVE_SAMPLE = 20
DEFAULT_MAX_COST_USD = 10.0


def _retrieval(args: argparse.Namespace) -> None:
    embedder = get_embedder(settings)
    retriever = Retriever(VectorIndex(settings.chroma_persist_dir, embedder))
    # load_corpus(), not generate_corpus(): must read the same documents the
    # index was actually built from (meridian.indexing build also reads from
    # disk), or a corpus-generation change that hasn't been re-written to
    # disk yet silently evaluates against different text than what's indexed.
    documents = load_corpus()

    report = evaluate_retrieval(retriever, documents, embedder_name=embedder.name, k=args.k)
    markdown = render_markdown(report)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(markdown)
    print(markdown)
    print(f"\nwrote {args.out}")


def _labels(args: argparse.Namespace) -> None:
    labels = build_labels(load_corpus(), load_catalog())
    write_labels(labels, args.out)
    print(f"wrote {len(labels)} labels to {args.out}")


def _retrieval_metrics() -> dict:
    embedder = get_embedder(settings)
    retriever = Retriever(VectorIndex(settings.chroma_persist_dir, embedder))
    m = evaluate_mode(retriever, load_corpus(), "hybrid", DEFAULT_K).overall
    return {
        "embedder": embedder.name,
        "n": m.n,
        "hit_at_1": m.hit_at_1,
        "recall_at_5": m.recall_at_k,
        "precision_at_5": m.recall_at_k / DEFAULT_K,
        "mrr": m.mrr,
    }


def _agents(args: argparse.Namespace) -> None:
    mode = "live" if args.live else "mock"
    labels = load_labels(args.labels)
    sample = args.sample if args.sample is not None else (DEFAULT_LIVE_SAMPLE if args.live else 0)
    chosen = args.incidents or pick_cases(labels, sample)
    stamp = datetime.now(timezone.utc)
    # each live run gets its own directory: never overwrite results that were paid for
    out_dir = args.out_dir or Path("reports/eval") / (f"live-{stamp:%Y%m%d-%H%M%S}" if args.live else "mock")

    if args.live:
        model = args.model or settings.anthropic_model
        judge_model = None if args.no_judge else args.judge_model
        if judge_model == model:
            print(f"warning: the judge is the model being judged ({model})")
        unpriced = [m for m in (model, judge_model) if m and m not in PRICES]
        if unpriced:
            print(f"warning: no price listed for {unpriced}; cost is not reported and the cap cannot see it")
        try:
            agent = AnthropicClient(settings.anthropic_api_key, model)
            judge = AnthropicClient(settings.anthropic_api_key, judge_model) if judge_model else None
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
        client, judge_client = (lambda: agent), ((lambda: judge) if judge else None)
        price_model, judge_price = model, judge_model or ""
        cap = args.max_cost_usd
        print(
            f"LIVE run: {len(chosen)} incidents x 2 architectures with {model}"
            + (f", judged by {judge_model}" if judge_model else "")
            + (f", stopping at ${cap:.2f}" if cap else ", no cost cap")
        )
    else:
        model, judge_model = "mock", None if args.no_judge else "mock"
        client = MockModel
        judge_client = None if args.no_judge else MockModel
        price_model = judge_price = settings.anthropic_model
        cap = None
        print(f"MOCK run (no API calls): {len(chosen)} incidents x 2 architectures")

    batch = f"{mode}-{stamp:%Y%m%d-%H%M%S}"

    def track(record: dict, trace) -> None:
        schema = record["instructions"]["schema"]
        run = history.from_trace(
            trace,
            batch=batch,
            mode=mode,
            checks=history.checks_from_eval_record(record),
            success=schema["final_output_valid"],
            price_model=price_model,
        )
        history.append(run, args.history_dir)

    try:
        records, stopped = run_eval(
            open_incidents(settings),
            labels,
            chosen,
            client=client,
            judge=judge_client,
            price_model=price_model,
            judge_price_model=judge_price,
            out_dir=out_dir,
            max_cost_usd=cap,
            on_run=track,
        )
    except EvalAborted as exc:
        raise SystemExit(f"eval aborted: {exc}") from None

    meta = {
        "mode": mode,
        "generated_at": stamp.strftime("%Y-%m-%d %H:%M UTC"),
        "model": model,
        "judge_model": judge_model,
        "incidents": len(chosen),
        "labelled": len(labels),
        "stopped_early": stopped,
    }
    results = build_results(records, meta, _retrieval_metrics())
    (out_dir / "results.json").write_text(json.dumps(results, indent=2))
    (out_dir / "report.md").write_text(render(results, records))
    print(f"\nwrote {out_dir}/report.md, results.json, records.jsonl and traces/")
    slo_path, rows = write_report(mode, args.history_dir)
    alerting = sorted({f"{r['architecture']}/{r['scope']} {r['slo']}: {r['status']}" for r in rows if r["status"] in ("page", "ticket")})
    print(f"wrote {slo_path}" + "".join(f"\n  {line}" for line in alerting))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m meridian.evals")
    sub = parser.add_subparsers(dest="command", required=True)

    retrieval = sub.add_parser("retrieval", help="Hit@1/recall@k/MRR + no-match and stale-contamination analysis")
    retrieval.add_argument("--out", type=Path, default=DEFAULT_REPORT_PATH)
    retrieval.add_argument("--k", type=int, default=DEFAULT_K)

    retrieval.set_defaults(func=_retrieval)

    labels = sub.add_parser("labels", help="rebuild the labelled eval set from the corpus (overwrites hand edits)")
    labels.add_argument("--out", type=Path, default=LABELS_PATH)
    labels.set_defaults(func=_labels)

    agents = sub.add_parser("agents", help="score both architectures on the labelled set (mock unless --live)")
    agents.add_argument("--live", action="store_true", help="call the Anthropic API (costs money)")
    agents.add_argument("--sample", type=int, default=None, help=f"incidents to run; 0 = all (default: all in mock, {DEFAULT_LIVE_SAMPLE} live)")
    agents.add_argument("--incidents", nargs="+", default=None)
    agents.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD, help="live only; 0 = no cap; checked between runs")
    agents.add_argument("--model", default=None, help="live only; override ANTHROPIC_MODEL")
    agents.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL)
    agents.add_argument("--no-judge", action="store_true")
    agents.add_argument("--labels", type=Path, default=LABELS_PATH)
    agents.add_argument("--out-dir", type=Path, default=None)
    agents.add_argument("--history-dir", type=Path, default=history.DEFAULT_DIR, help="run history for the SLOs")
    agents.set_defaults(func=_agents)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
