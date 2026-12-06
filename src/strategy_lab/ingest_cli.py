"""Command-line entry points for writing dataset snapshots."""

import argparse
import csv
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from zipfile import BadZipFile

from .bar_csv import utc_timestamp
from .binance import ingest_binance
from .coinbase import ingest_coinbase
from .stocks import import_stock_csv


def configure_ingest(parser: argparse.ArgumentParser) -> None:
    sources = parser.add_subparsers(dest="market", required=True)
    binance = sources.add_parser("binance", help="download daily Binance Spot klines")
    coinbase = sources.add_parser("coinbase", help="download daily Coinbase Advanced spot candles")
    binance.add_argument("symbol", help="exchange symbol, such as BTCUSDT")
    coinbase.add_argument("symbol", help="Coinbase spot product, such as BTC-USD")
    for crypto in (binance, coinbase):
        crypto.add_argument("--start", type=date.fromisoformat, required=True, help="first UTC day")
        crypto.add_argument("--end", type=date.fromisoformat, required=True, help="exclusive UTC end")
    binance.add_argument("--source", choices=("archive", "rest"), default="archive")

    stocks = sources.add_parser("stocks", help="import daily equity bars from CSV")
    stocks.add_argument("bars", type=Path, help="CSV containing open_time, close_time, open, close")
    stocks.add_argument("--sessions", type=Path, required=True, help="CSV with expected exchange sessions")
    stocks.add_argument("--symbol", required=True)
    stocks.add_argument("--feed", required=True, help="origin of the bars, such as alpaca-sip")
    stocks.add_argument("--adjustment", choices=("raw", "split", "total-return"), required=True)

    for command in (binance, coinbase, stocks):
        command.add_argument("--store", type=Path, default=Path("data"), help="snapshot store directory")
        command.add_argument(
            "--as-of",
            help="exclude bars closing after this ISO 8601 timestamp; defaults to the current UTC time",
        )


def run_ingest(args: argparse.Namespace) -> int:
    try:
        as_of = utc_timestamp(args.as_of) if args.as_of else datetime.now(timezone.utc)
        if args.market == "binance":
            snapshot = ingest_binance(
                args.symbol, args.start, args.end, args.store, source=args.source, as_of=as_of,
            )
        elif args.market == "coinbase":
            snapshot = ingest_coinbase(args.symbol, args.start, args.end, args.store, as_of=as_of)
        else:
            snapshot = import_stock_csv(
                args.bars, args.sessions, args.store, symbol=args.symbol,
                feed=args.feed, adjustment=args.adjustment, as_of=as_of,
            )
    except (BadZipFile, OSError, OverflowError, ValueError, csv.Error) as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2

    print(json.dumps({
        "snapshot_id": snapshot.snapshot_id,
        "manifest": str(snapshot.manifest),
        "bars": str(snapshot.bars),
        "bar_count": snapshot.bar_count,
    }, indent=2))
    return 0
