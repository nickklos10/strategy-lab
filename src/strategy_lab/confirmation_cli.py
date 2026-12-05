"""Pre-register a future test window and persist its first confirmation result."""

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from decimal import DecimalException
from pathlib import Path

from .bar_csv import utc_timestamp
from .confirmation_plan import Policy, freeze, read_plan, save_plan
from .snapshots import put_immutable, verify_snapshot


def configure_confirmation(commands) -> None:
    lock = commands.add_parser("freeze-confirmation", help="freeze a shortlist and a future test window")
    lock.add_argument("report", type=Path, help="walk-forward discovery report")
    lock.add_argument("--discovery-snapshot", required=True, type=Path)
    lock.add_argument("--start", required=True, help="ISO 8601 first scored open")
    lock.add_argument("--end", required=True, help="ISO 8601 last scored close")
    lock.add_argument("--alpha", type=float, default=0.05)
    lock.add_argument("--min-edge-bps", required=True, type=float, help="required mean excess per session")
    lock.add_argument("--min-observations", type=int, default=60)
    lock.add_argument("--min-fills", type=int, default=2)
    lock.add_argument("--block-lengths", type=int, nargs="+", default=(5, 10, 20),
                      help="primary expected block length followed by sensitivity lengths")
    lock.add_argument("--resamples", type=int, default=9999)
    lock.add_argument("--seed", type=int, default=0)
    lock.add_argument("--store", type=Path, default=Path("data"))

    score = commands.add_parser("confirm", help="evaluate a frozen plan on its completed test window")
    score.add_argument("--plan", type=Path, required=True)
    score.add_argument("--snapshot", type=Path, required=True)


def freeze_report(args: argparse.Namespace, now: datetime) -> dict:
    plan = freeze(
        args.report.read_bytes(),
        verify_snapshot(args.discovery_snapshot),
        frozen_at=now,
        start=utc_timestamp(args.start),
        end=utc_timestamp(args.end),
        policy=Policy(
            alpha=args.alpha, min_edge_bps=args.min_edge_bps, min_observations=args.min_observations,
            min_fills=args.min_fills, block_lengths=tuple(args.block_lengths),
            resamples=args.resamples, seed=args.seed,
        ),
    )
    path = save_plan(plan, args.store)
    return {"plan_id": path.stem, "plan": str(path), "candidate_count": len(plan.candidates)}


def confirm_report(plan_path: Path, snapshot_path: Path, now: datetime) -> dict:
    plan = read_plan(plan_path)
    snapshot = verify_snapshot(snapshot_path)
    if plan_path.parent.name != "confirmation_plans":
        raise ValueError("use the plan from its confirmation_plans directory")
    result_path = plan_path.parent.parent / "confirmation_results" / plan_path.name
    if result_path.exists():
        report = json.loads(result_path.read_bytes())
        if not isinstance(report, dict) or report.get("plan_id") != plan_path.stem:
            raise ValueError("stored confirmation result does not match the plan")
        if report.get("confirmation_snapshot_id") != snapshot.snapshot_id:
            raise ValueError("this plan already recorded a result for a different confirmation snapshot")
        return report

    try:
        from .confirmation import confirm
    except ModuleNotFoundError as exc:
        if exc.name != "numpy":
            raise
        raise ValueError("install the statistics extra to run confirmation: pip install '.[statistics]'") from exc

    report = {"plan_id": plan_path.stem, **confirm(plan, snapshot, now=now)}
    payload = (json.dumps(report, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    put_immutable(result_path, payload)
    return json.loads(payload)


def run_confirmation(args: argparse.Namespace) -> int:
    try:
        now = datetime.now(timezone.utc)
        report = (freeze_report(args, now) if args.command == "freeze-confirmation"
                  else confirm_report(args.plan, args.snapshot, now))
        print(json.dumps(report, indent=2, allow_nan=False))
    except (OSError, ValueError, DecimalException, OverflowError, csv.Error) as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2
    return 0
