"""Create market-data snapshots and run reproducible backtests."""

import argparse
import csv
import json
import sys
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal, DecimalException
from pathlib import Path

from .backtest import Bar, Costs, run_backtest
from .bar_csv import read_bars
from .confirmation_cli import configure_confirmation, run_confirmation
from .confirmation_plan import BENCHMARK
from .ingest_cli import configure_ingest, run_ingest
from .snapshots import load_snapshot, sha256
from .strategies import read_search_spec
from .walk_forward import walk_forward


def momentum(bar: Bar, previous: Bar | None) -> bool:
    return previous is not None and bar.close_price > previous.close_price


def buy_and_hold(_bar: Bar, previous: Bar | None) -> bool:
    return previous is not None


def encode_value(value: object) -> str:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"unsupported report value: {type(value).__name__}")


def decimal_argument(value: str) -> Decimal:
    try:
        return Decimal(value)
    except DecimalException as exc:
        raise argparse.ArgumentTypeError("expected a decimal number") from exc


def configure_research_inputs(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("bars", type=Path, nargs="?", help="CSV with open_time, close_time, open, close")
    source.add_argument("--snapshot", type=Path, help="verify and use a stored snapshot manifest")
    parser.add_argument("--initial-cash", type=decimal_argument, default=Decimal("10000"))
    parser.add_argument("--fee-bps", type=decimal_argument, required=True)
    parser.add_argument("--slippage-bps", type=decimal_argument, required=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    configure_research_inputs(commands.add_parser("backtest", help="run momentum and its passive benchmark"))
    search = commands.add_parser("walk-forward", help="select strategy settings on rolling training windows")
    configure_research_inputs(search)
    search.add_argument("--spec", type=Path, required=True, help="JSON strategy and window specification")
    configure_ingest(commands.add_parser("ingest", help="validate and snapshot daily market data"))
    configure_confirmation(commands)

    args = parser.parse_args(argv)
    if args.command == "ingest":
        return run_ingest(args)
    if args.command in {"freeze-confirmation", "confirm"}:
        return run_confirmation(args)
    try:
        raw, snapshot_id = load_snapshot(args.snapshot) if args.snapshot else (args.bars.read_bytes(), None)
        bars = read_bars(raw)
        costs = Costs(args.fee_bps, args.slippage_bps)
        if args.command == "walk-forward":
            spec_bytes = args.spec.read_bytes()
            spec = read_search_spec(spec_bytes)
            evaluation = walk_forward(bars, spec, initial_cash=args.initial_cash, costs=costs)
            results = {
                "spec_sha256": sha256(spec_bytes),
                "spec": asdict(spec),
                "warmup_bars": spec.warmup_bars,
                "benchmark": BENCHMARK,
                **asdict(evaluation),
            }
        else:
            strategy = run_backtest(bars, momentum, initial_cash=args.initial_cash, costs=costs)
            benchmark = run_backtest(bars, buy_and_hold, initial_cash=args.initial_cash, costs=costs)
            results = {
                "strategy": {"name": "one_bar_momentum", **asdict(strategy)},
                "benchmark": {"name": "buy_and_hold", **asdict(benchmark)},
            }
    except (OSError, ValueError, DecimalException, csv.Error) as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2

    report = {
        "schema_version": 1,
        "bars_sha256": sha256(raw),
        "bar_count": len(bars),
        "initial_cash": args.initial_cash,
        "costs": asdict(costs),
        **results,
    }
    if snapshot_id is not None:
        report["snapshot_id"] = snapshot_id
    print(json.dumps(report, default=encode_value, indent=2))
    return 0
