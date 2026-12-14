"""Agent SLOs from the recorded run history.

    python -m meridian.observability report                  # live runs
    python -m meridian.observability report --mode mock
    python -m meridian.observability baseline                # pin the newest batch as the quality baseline
    python -m meridian.observability report --fail-on-page   # exit 1 if any SLO would page
"""

from __future__ import annotations

import argparse
from pathlib import Path

from meridian.observability import slos
from meridian.observability.history import DEFAULT_DIR, load
from meridian.observability.report import write_report


def _report(args: argparse.Namespace) -> None:
    path, rows = write_report(
        args.mode, args.dir, success_target=args.success_target, quality_target=args.quality_target
    )
    for row in rows:
        print(f"{row['status']:<17} {row['slo']:<23} {row['architecture']:<6} {row['scope']:<12} "
              f"{row['bad']}/{row['events']} bad")
    print(f"wrote {path}")
    if args.fail_on_page and any(row["status"] == "page" for row in rows):
        raise SystemExit(1)


def _baseline(args: argparse.Namespace) -> None:
    try:
        baseline = slos.pin_baseline(load(args.mode, args.dir), args.mode, args.dir, args.batch)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    print(f"pinned batch {baseline['batch']} ({len(baseline['checks'])} runs) as the {args.mode} quality baseline")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m meridian.observability", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, func in (("report", _report), ("baseline", _baseline)):
        p = sub.add_parser(name)
        p.add_argument("--mode", choices=("live", "mock"), default="live")
        p.add_argument("--dir", type=Path, default=DEFAULT_DIR)
        p.set_defaults(func=func)
    sub.choices["report"].add_argument("--success-target", type=float, default=slos.TASK_SUCCESS_TARGET)
    sub.choices["report"].add_argument("--quality-target", type=float, default=slos.QUALITY_TARGET)
    sub.choices["report"].add_argument("--fail-on-page", action="store_true")
    sub.choices["baseline"].add_argument("--batch", default=None)
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
