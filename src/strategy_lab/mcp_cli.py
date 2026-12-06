"""Command line entry point for local or authenticated HTTP MCP."""

import argparse
import csv
import json
import os
import sys
from decimal import Decimal, DecimalException
from pathlib import Path

from .bar_csv import read_bars
from .confirmation_plan import parse_costs
from .mcp_catalog import Limits, read_catalog
from .mcp_discovery import Discovery
from .reports import report_bytes
from .snapshots import put_immutable, verify_snapshot


def configure_mcp(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--catalog", type=Path, required=True, help="operator-approved discovery catalog")
    parser.add_argument("--state", type=Path, help="durable service state, defaults to mcp_state beside the catalog")
    parser.add_argument("--paper-reviews", type=Path, help="optional directory of operator-published paper reports")
    parser.add_argument("--check", action="store_true", help="verify the MCP installation and catalog, then exit")
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--port", type=int, default=8765, help="loopback HTTP port")
    parser.add_argument("--public-url", help="optional HTTPS /mcp endpoint forwarded by a TLS reverse proxy")


def mcp_main(args: argparse.Namespace) -> int:
    try:
        from .mcp_server import serve
    except ModuleNotFoundError as exc:
        if exc.name not in {"mcp", "uvicorn", "starlette"}:
            raise
        print("strategy-lab: install the MCP extra with pip install '.[mcp]'", file=sys.stderr)
        return 2

    try:
        if not 1 <= args.port <= 65535:
            raise ValueError("MCP port must be between 1 and 65535")
        catalog = read_catalog(args.catalog)
        if args.check:
            return 0
        service = Discovery(catalog, args.state or args.catalog.parent / "mcp_state")
        try:
            serve(
                service, transport=args.transport, port=args.port, public_url=args.public_url,
                token=os.environ.get("STRATEGY_LAB_MCP_TOKEN", ""),
                paper_reviews=args.paper_reviews,
            )
        finally:
            service.close()
    except (OSError, ValueError, DecimalException, OverflowError, csv.Error) as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2
    return 0


def configure_mcp_init(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--snapshot", type=Path, required=True, help="approve one verified discovery snapshot")
    parser.add_argument("--initial-cash", default="10000")
    parser.add_argument("--fee-bps", required=True)
    parser.add_argument("--slippage-bps", required=True)


def mcp_init(args: argparse.Namespace) -> int:
    try:
        snapshot = verify_snapshot(args.snapshot)
        bars = read_bars(snapshot.raw_bars)
        limits = Limits(max_bars=2000, max_trials=1000, max_signal_operations=20_000_000)
        if not 1 <= len(bars) <= limits.max_bars:
            raise ValueError("MCP setup needs a discovery snapshot with 1 to 2000 bars")
        initial_cash = Decimal(args.initial_cash)
        if not initial_cash.is_finite() or initial_cash <= 0:
            raise ValueError("initial cash must be finite and positive")
        parse_costs({"fee_bps": args.fee_bps, "slippage_bps": args.slippage_bps})
        path = args.snapshot.resolve().parent.parent / "catalog.json"
        catalog = {
            "schema_version": 1,
            "datasets": [{"name": snapshot.market.get("symbol", snapshot.snapshot_id),
                          "snapshot_id": snapshot.snapshot_id, "approved_through": bars[-1].close_time.isoformat()}],
            "execution": {"initial_cash": args.initial_cash,
                          "costs": {"fee_bps": args.fee_bps, "slippage_bps": args.slippage_bps}},
            "limits": vars(limits),
        }
        payload = report_bytes(catalog)
        if path.exists() and path.read_bytes() != payload:
            raise ValueError(f"a different catalog exists at {path}; use it or create a separate discovery store")
        put_immutable(path, payload)
        print(json.dumps({"catalog": str(path), "snapshot_id": snapshot.snapshot_id}, indent=2))
    except (OSError, ValueError, DecimalException, OverflowError, csv.Error) as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2
    return 0
