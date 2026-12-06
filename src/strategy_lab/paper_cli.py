"""Paper campaign enrollment, shadow observation, and external reconciliation."""

import argparse
import csv
import json
import sqlite3
import sys
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
from pathlib import Path

from .bar_csv import utc_timestamp
from .confirmation_plan import parse_candidate
from .paper import advance, enroll, import_events, reconcile, status
from .paper_review import publish_review


def candidate_argument(value: str):
    try:
        rule, lookback = value.split(":", 1)
        return parse_candidate({"rule": rule, "lookback": int(lookback)})
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a strategy rule and lookback, such as momentum:3") from exc


def configure_paper(parser: argparse.ArgumentParser) -> None:
    operations = parser.add_subparsers(dest="operation", required=True)
    register = operations.add_parser("enroll", help="enroll the confirmed shortlist or a single passed candidate")
    register.add_argument("--plan", type=Path, required=True)
    register.add_argument("--candidate", type=candidate_argument)
    register.add_argument("--start", required=True, help="first scored open as an ISO 8601 timestamp")
    register.add_argument("--mode", choices=("shadow", "external", "manual-shadow"), default="shadow")
    register.add_argument("--feed", help="paper market data feed, defaults to the confirmation feed")
    register.add_argument("--min-orders", type=int, default=4, help="minimum completed orders with fills")
    register.add_argument("--store", type=Path, default=Path("data/paper"))

    watch = operations.add_parser("advance", help="apply new verified market bars")
    watch.add_argument("--snapshot", type=Path, required=True)
    watch.add_argument("--quotes", type=Path, help="manual-shadow quote and skip log (JSON)")
    receive = operations.add_parser("import-events", help="import a JSON batch of external paper events")
    receive.add_argument("events", type=Path)
    audit = operations.add_parser("reconcile", help="compare an external paper balance with the local ledger")
    audit.add_argument("--cash", required=True)
    audit.add_argument("--units", required=True)
    audit.add_argument("--as-of", required=True)
    view = operations.add_parser("status", help="show paper ledger, observation coverage, and review status")
    view.add_argument("--details", action="store_true", help="include orders and fill events")
    publish = operations.add_parser("publish-review", help="publish a read-only paper report for agents")
    publish.add_argument("--store", type=Path, required=True, help="directory of published paper reviews")
    for operation in (watch, receive, audit, view, publish):
        operation.add_argument("--campaign", required=True, type=Path)


def paper_main(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    try:
        if args.operation == "enroll":
            paths = enroll(
                args.plan, args.store, candidate=args.candidate, mode=args.mode, start=utc_timestamp(args.start),
                now=now, feed=args.feed, min_orders=args.min_orders,
            )
            report = {"campaigns": [str(path) for path in paths]}
        elif args.operation == "advance":
            report = advance(args.campaign, args.snapshot, now=now,
                             quotes=args.quotes.read_bytes() if args.quotes else None)
        elif args.operation == "import-events":
            report = import_events(args.campaign, args.events.read_bytes(), now=now)
        elif args.operation == "reconcile":
            report = reconcile(
                args.campaign, cash=Decimal(args.cash), units=Decimal(args.units),
                observed=utc_timestamp(args.as_of), now=now,
            )
        elif args.operation == "publish-review":
            report = publish_review(args.campaign, args.store)
        else:
            report = status(args.campaign, details=args.details)
        print(json.dumps(report, indent=2, allow_nan=False))
        if args.operation == "reconcile":
            return 0 if report["submitted_reconciliation_matches"] else 1
    except (OSError, ValueError, DecimalException, OverflowError, csv.Error, sqlite3.Error) as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2
    return 0
