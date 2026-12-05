"""Read one bar series and emit a reproducible JSON backtest report."""

import argparse
import csv
import hashlib
import io
import json
import sys
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal, DecimalException
from pathlib import Path

from .backtest import Bar, Costs, run_backtest

COLUMNS = {"open_time", "close_time", "open", "close"}


def read_bars(raw: bytes) -> tuple[Bar, ...]:
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    header = reader.fieldnames
    if header is None or len(header) != len(COLUMNS) or set(header) != COLUMNS:
        raise ValueError("CSV must have exactly these columns: open_time, close_time, open, close")

    bars = []
    for row in reader:
        try:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("expected four values")
            bars.append(Bar(
                datetime.fromisoformat(row["open_time"].strip()),
                datetime.fromisoformat(row["close_time"].strip()),
                Decimal(row["open"].strip()),
                Decimal(row["close"].strip()),
            ))
        except (ValueError, DecimalException) as exc:
            raise ValueError(f"CSV line {reader.line_num}: {exc}") from exc
    return tuple(bars)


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    backtest = commands.add_parser("backtest", help="run momentum and its passive benchmark")
    backtest.add_argument("bars", type=Path, help="CSV with open_time, close_time, open, close")
    backtest.add_argument("--initial-cash", type=decimal_argument, default=Decimal("10000"))
    backtest.add_argument("--fee-bps", type=decimal_argument, required=True)
    backtest.add_argument("--slippage-bps", type=decimal_argument, required=True)

    args = parser.parse_args(argv)
    try:
        raw = args.bars.read_bytes()
        bars = read_bars(raw)
        costs = Costs(args.fee_bps, args.slippage_bps)
        strategy = run_backtest(bars, momentum, initial_cash=args.initial_cash, costs=costs)
        benchmark = run_backtest(bars, buy_and_hold, initial_cash=args.initial_cash, costs=costs)
    except (OSError, ValueError, DecimalException, csv.Error) as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2

    report = {
        "schema_version": 1,
        "bars_sha256": hashlib.sha256(raw).hexdigest(),
        "bar_count": len(bars),
        "initial_cash": args.initial_cash,
        "costs": asdict(costs),
        "strategy": {"name": "one_bar_momentum", **asdict(strategy)},
        "benchmark": {"name": "buy_and_hold", **asdict(benchmark)},
    }
    print(json.dumps(report, default=encode_value, indent=2))
    return 0
