"""Shared JSON output for discovery and automated runs."""

import json
from collections import Counter
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal

from .backtest import Costs
from .bar_csv import read_bars
from .confirmation_plan import BENCHMARK
from .snapshots import sha256
from .strategies import read_search_spec
from .walk_forward import walk_forward


def encode_value(value: object) -> str:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"unsupported report value: {type(value).__name__}")


def report_bytes(report: dict) -> bytes:
    return (json.dumps(report, default=encode_value, indent=2, allow_nan=False) + "\n").encode("utf-8")


def discovery_report(
    raw: bytes, spec_bytes: bytes, *, initial_cash: Decimal, costs: Costs, snapshot_id: str | None
) -> dict:
    bars = read_bars(raw)
    spec = read_search_spec(spec_bytes)
    evaluation = walk_forward(bars, spec, initial_cash=initial_cash, costs=costs)
    report = {
        "schema_version": 1,
        "bars_sha256": sha256(raw),
        "bar_count": len(bars),
        "initial_cash": initial_cash,
        "costs": asdict(costs),
        "spec_sha256": sha256(spec_bytes),
        "spec": asdict(spec),
        "warmup_bars": spec.warmup_bars,
        "benchmark": BENCHMARK,
        **asdict(evaluation),
    }
    if snapshot_id is not None:
        report["snapshot_id"] = snapshot_id
    return report


def summarize_discovery(report: dict) -> dict:
    selection = set()
    rejected = Counter()
    trials = 0
    for fold in report["folds"]:
        if fold["selected"] is not None:
            choice = fold["selected"]
            selection.add((choice["rule"], choice["lookback"]))
        for trial in fold["trials"]:
            trials += 1
            if trial["rejection"]:
                rejected[trial["rejection"]] += 1
    return {
        "bar_count": report["bar_count"],
        "spec_sha256": report["spec_sha256"],
        "folds": len(report["folds"]),
        "trials": trials,
        "cash_folds": sum(fold["selected"] is None for fold in report["folds"]),
        "rejections": dict(sorted(rejected.items())),
        "selected": [{"rule": rule, "lookback": lookback} for rule, lookback in sorted(selection)],
    }
