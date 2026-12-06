"""Create market-data snapshots and run reproducible backtests."""

import argparse
import csv
import json
import sys
from dataclasses import asdict
from decimal import Decimal, DecimalException
from pathlib import Path

from .backtest import Bar, Costs, run_backtest
from .bar_csv import read_bars
from .confirmation_cli import configure_confirmation, run_confirmation
from .ingest_cli import configure_ingest, run_ingest
from .mcp_cli import configure_mcp, configure_mcp_init, mcp_init, mcp_main
from .nightly_cli import configure_nightly, nightly_main
from .paper_cli import configure_paper, paper_main
from .reports import discovery_report, encode_value
from .snapshots import load_snapshot, sha256


def momentum(bar: Bar, previous: Bar | None) -> bool:
    return previous is not None and bar.close_price > previous.close_price


def buy_and_hold(_bar: Bar, previous: Bar | None) -> bool:
    return previous is not None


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
    configure_nightly(commands.add_parser("nightly", help="run a dated research slot and write its brief"))
    configure_paper(commands.add_parser("paper", help="track confirmed strategies in paper campaigns"))
    configure_mcp(commands.add_parser("mcp", help="serve an approved discovery catalog to MCP clients"))
    configure_mcp_init(commands.add_parser("mcp-init", help="build a starter MCP catalog for a discovery snapshot"))

    args = parser.parse_args(argv)
    if args.command == "ingest":
        return run_ingest(args)
    if args.command in {"freeze-confirmation", "confirm"}:
        return run_confirmation(args)
    if args.command == "nightly":
        return nightly_main(args)
    if args.command == "paper":
        return paper_main(args)
    if args.command == "mcp":
        return mcp_main(args)
    if args.command == "mcp-init":
        return mcp_init(args)
    try:
        raw, snapshot_id = load_snapshot(args.snapshot) if args.snapshot else (args.bars.read_bytes(), None)
        costs = Costs(args.fee_bps, args.slippage_bps)
        if args.command == "walk-forward":
            report = discovery_report(
                raw, args.spec.read_bytes(), initial_cash=args.initial_cash, costs=costs, snapshot_id=snapshot_id
            )
            print(json.dumps(report, default=encode_value, indent=2))
            return 0
        bars = read_bars(raw)
        strategy = run_backtest(bars, momentum, initial_cash=args.initial_cash, costs=costs)
        benchmark = run_backtest(bars, buy_and_hold, initial_cash=args.initial_cash, costs=costs)
    except (OSError, ValueError, DecimalException, csv.Error) as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2

    report = {
        "schema_version": 1,
        "bars_sha256": sha256(raw),
        "bar_count": len(bars),
        "initial_cash": args.initial_cash,
        "costs": asdict(costs),
        "strategy": {"name": "one_bar_momentum", **asdict(strategy)},
        "benchmark": {"name": "buy_and_hold", **asdict(benchmark)},
    }
    if snapshot_id is not None:
        report["snapshot_id"] = snapshot_id
    print(json.dumps(report, default=encode_value, indent=2))
    return 0
