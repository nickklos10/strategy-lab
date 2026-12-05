"""Operator-approved, bounded datasets for the discovery-only MCP service."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

from .backtest import Costs, check_bar_order
from .bar_csv import read_bars, utc_timestamp
from .confirmation_plan import parse_costs
from .snapshots import VerifiedSnapshot, verify_snapshot
from .strategies import SearchSpec, strict_object, with_fields


def object_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("expected a SHA-256 identifier")
    return value


@dataclass(frozen=True)
class Dataset:
    name: str
    snapshot: VerifiedSnapshot
    approved_through: datetime
    first_open: datetime
    last_close: datetime
    bar_count: int

    def summary(self) -> dict:
        return {
            "name": self.name,
            "snapshot_id": self.snapshot.snapshot_id,
            "market": self.snapshot.market,
            "bar_count": self.bar_count,
            "first_open": self.first_open.isoformat(),
            "last_close": self.last_close.isoformat(),
            "approved_through": self.approved_through.isoformat(),
        }


@dataclass(frozen=True)
class Limits:
    max_bars: int
    max_trials: int
    max_signal_operations: int

    def check_search(self, spec: SearchSpec, bars: int) -> None:
        windows = spec.windows
        remaining = bars - windows.train_bars - windows.gap_bars
        folds = remaining // windows.test_bars
        if folds < 1:
            raise ValueError("the dataset needs a complete train and test window")
        trials = folds * sum(len(family.lookbacks) for family in spec.families)
        operations = spec.warmup_bars * (
            trials * (windows.train_bars + windows.validation_folds * spec.warmup_bars)
            + folds * (windows.test_bars + spec.warmup_bars)
        )
        if trials > self.max_trials or operations > self.max_signal_operations:
            raise ValueError("strategy search exceeds the configured research budget")


@dataclass(frozen=True)
class Catalog:
    datasets: dict[str, Dataset]
    initial_cash: Decimal
    costs: Costs
    limits: Limits


def read_catalog(path: Path) -> Catalog:
    data = with_fields(
        json.loads(path.read_bytes(), object_pairs_hook=strict_object),
        {"schema_version", "datasets", "execution", "limits"}, "discovery catalog",
    )
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("unsupported discovery catalog schema")
    settings = with_fields(data["execution"], {"initial_cash", "costs"}, "catalog execution policy")
    initial_cash = Decimal(str(settings["initial_cash"]))
    if not initial_cash.is_finite() or initial_cash <= 0:
        raise ValueError("catalog initial cash must be finite and positive")
    costs = parse_costs(settings["costs"])
    caps = with_fields(data["limits"], {"max_bars", "max_trials", "max_signal_operations"}, "catalog limits")
    if any(type(cap) is not int or cap < 1 for cap in caps.values()):
        raise ValueError("catalog limits must be positive integers")
    limits = Limits(**caps)
    if not isinstance(data["datasets"], list) or not data["datasets"]:
        raise ValueError("approve at least one discovery snapshot")

    datasets = {}
    for raw in data["datasets"]:
        entry = with_fields(raw, {"name", "snapshot_id", "approved_through"}, "catalog dataset")
        snapshot_id = object_id(entry["snapshot_id"])
        if snapshot_id in datasets:
            raise ValueError("a discovery snapshot may appear only once")
        name, through_text = entry["name"], entry["approved_through"]
        if not isinstance(name, str) or not name.strip() or not isinstance(through_text, str):
            raise ValueError("each discovery dataset needs a name and an approved timestamp")
        through = utc_timestamp(through_text)
        snapshot = verify_snapshot(path.parent / "snapshots" / f"{snapshot_id}.json")
        bars = read_bars(snapshot.raw_bars)
        if not 1 <= len(bars) <= limits.max_bars:
            raise ValueError(f"discovery dataset {name!r} exceeds the catalog bar bounds or has no bars")
        for previous, current in pairwise(bars):
            check_bar_order(previous, current)
        if bars[-1].close_time > through:
            raise ValueError(f"discovery dataset {name!r} exceeds its approved time boundary")
        datasets[snapshot_id] = Dataset(name, snapshot, through, bars[0].open_time, bars[-1].close_time, len(bars))

    return Catalog(datasets, initial_cash, costs, limits)
