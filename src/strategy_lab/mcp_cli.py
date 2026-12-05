"""Command line entry point for local or authenticated HTTP MCP."""

import argparse
import csv
import os
import sys
from decimal import DecimalException
from pathlib import Path

from .mcp_catalog import read_catalog
from .mcp_discovery import Discovery


def configure_mcp(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--catalog", type=Path, required=True, help="operator-approved discovery catalog")
    parser.add_argument("--state", type=Path, help="durable service state, defaults to mcp_state beside the catalog")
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
        service = Discovery(catalog, args.state or args.catalog.parent / "mcp_state")
        try:
            serve(
                service, transport=args.transport, port=args.port, public_url=args.public_url,
                token=os.environ.get("STRATEGY_LAB_MCP_TOKEN", ""),
            )
        finally:
            service.close()
    except (OSError, ValueError, DecimalException, OverflowError, csv.Error) as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2
    return 0
