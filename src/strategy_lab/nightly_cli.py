"""CLI for a scheduled research slot and its morning brief."""

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from .nightly import STAGE_ERRORS, run_nightly


def configure_nightly(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--store", type=Path, default=Path("data"))
    parser.add_argument("--date", type=date.fromisoformat, help="UTC cutoff date, defaulting to today")


def nightly_main(args: argparse.Namespace) -> int:
    try:
        now = datetime.now(timezone.utc)
        directory, result = run_nightly(args.config, args.store, args.date or now.date(), now=now)
    except STAGE_ERRORS as exc:
        print(f"strategy-lab: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "run_id": result["run_id"], "status": result["status"],
        "manifest": str(directory / "manifest.json"), "brief": str(directory / "brief.md"),
    }, indent=2))
    return 0 if result["status"] == "complete" else 1
