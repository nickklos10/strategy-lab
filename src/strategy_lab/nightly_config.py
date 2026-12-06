"""Inputs for a named nightly research run."""

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import ClassVar

from .binance import ingest_binance
from .bar_csv import utc_timestamp
from .coinbase import FEED as COINBASE_FEED, ingest_coinbase, market_metadata as coinbase_market
from .confirmation_plan import parse_costs
from .backtest import Costs
from .snapshots import Snapshot
from .stocks import import_stock_csv
from .strategies import strict_object, with_fields


@dataclass(frozen=True)
class BinanceSource:
    symbol: str
    feed: str
    days: int

    def market(self) -> dict[str, str]:
        return {
            "asset_class": "crypto", "venue": "binance_spot", "symbol": self.symbol,
            "adjustment": "raw", "interval": "1d",
        }

    def acquire(self, _root: Path, store: Path, cutoff: datetime, protect_from: datetime | None) -> Snapshot:
        day = cutoff.date()
        return ingest_binance(
            self.symbol, day - timedelta(days=self.days), day, store,
            source=self.feed, as_of=cutoff, protect_from=protect_from,
        )


@dataclass(frozen=True)
class CoinbaseSource:
    symbol: str
    days: int
    feed: ClassVar[str] = COINBASE_FEED

    def market(self) -> dict[str, str]:
        return coinbase_market(self.symbol)

    def acquire(self, _root: Path, store: Path, cutoff: datetime, protect_from: datetime | None) -> Snapshot:
        day = cutoff.date()
        return ingest_coinbase(
            self.symbol, day - timedelta(days=self.days), day, store,
            as_of=cutoff, protect_from=protect_from,
        )


@dataclass(frozen=True)
class StockSource:
    symbol: str
    feed: str
    adjustment: str
    bars: str
    sessions: str

    def market(self) -> dict[str, str]:
        return {
            "asset_class": "equity", "symbol": self.symbol, "feed": self.feed,
            "adjustment": self.adjustment, "interval": "1d",
        }

    def acquire(self, root: Path, store: Path, cutoff: datetime, protect_from: datetime | None) -> Snapshot:
        return import_stock_csv(
            root / self.bars, root / self.sessions, store, symbol=self.symbol,
            feed=self.feed, adjustment=self.adjustment, as_of=cutoff, protect_from=protect_from,
        )


MarketSource = BinanceSource | CoinbaseSource | StockSource


@dataclass(frozen=True)
class Job:
    name: str
    spec: str
    initial_cash: Decimal
    costs: Costs
    source: MarketSource


@dataclass(frozen=True)
class Confirmation:
    plan: str
    snapshot: str


@dataclass(frozen=True)
class PaperJob:
    plan: str
    start: datetime
    source: MarketSource
    min_orders: int


@dataclass(frozen=True)
class NightlyConfig:
    name: str
    jobs: tuple[Job, ...]
    confirmations: tuple[Confirmation, ...]
    paper: tuple[PaperJob, ...]


def required_text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a nonempty string")
    return value


def slug(value: object, label: str) -> str:
    name = required_text(value, label)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", name):
        raise ValueError(f"{label} must use lowercase letters, digits, underscores, or hyphens")
    return name


def read_source(raw: object) -> MarketSource:
    if not isinstance(raw, dict):
        raise ValueError("market source must be an object")
    if raw.get("type") == "binance":
        data = with_fields(raw, {"type", "symbol", "feed", "days"}, "Binance source")
        if type(data["days"]) is not int or data["days"] < 1 or data["feed"] not in ("archive", "rest"):
            raise ValueError("Binance source needs positive days and an archive or rest feed")
        return BinanceSource(required_text(data["symbol"], "Binance symbol"), data["feed"], data["days"])
    if raw.get("type") == "coinbase":
        data = with_fields(raw, {"type", "symbol", "days"}, "Coinbase source")
        if type(data["days"]) is not int or data["days"] < 1:
            raise ValueError("Coinbase source needs positive days")
        return CoinbaseSource(required_text(data["symbol"], "Coinbase product"), data["days"])
    if raw.get("type") == "stocks":
        data = with_fields(raw, {"type", "symbol", "feed", "adjustment", "bars", "sessions"}, "stock source")
        return StockSource(**{key: required_text(value, key) for key, value in data.items() if key != "type"})
    raise ValueError("market source type must be binance, coinbase, or stocks")


def read_config(payload: bytes) -> NightlyConfig:
    content = json.loads(payload, object_pairs_hook=strict_object)
    if isinstance(content, dict):
        content.setdefault("paper", [])
    data = with_fields(
        content, {"schema_version", "name", "jobs", "confirmations", "paper"}, "nightly config",
    )
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("unsupported nightly config schema")
    if any(not isinstance(data[key], list) for key in ("jobs", "confirmations", "paper")):
        raise ValueError("nightly jobs, confirmations, and paper must be lists")
    jobs = []
    for item in data["jobs"]:
        job = with_fields(item, {"name", "spec", "initial_cash", "costs", "source"}, "nightly job")
        cash = Decimal(str(job["initial_cash"]))
        if not cash.is_finite() or cash <= 0:
            raise ValueError("nightly job initial cash must be finite and positive")
        jobs.append(Job(
            slug(job["name"], "job name"), required_text(job["spec"], "spec path"),
            cash, parse_costs(job["costs"]), read_source(job["source"]),
        ))
    confirmations = []
    for item in data["confirmations"]:
        entry = with_fields(item, {"plan", "snapshot"}, "nightly confirmation")
        confirmations.append(Confirmation(
            required_text(entry["plan"], "plan path"), required_text(entry["snapshot"], "snapshot path")
        ))
    paper = []
    for item in data["paper"]:
        entry = with_fields(item, {"plan", "start", "source", "min_orders"}, "nightly paper campaign")
        if type(entry["min_orders"]) is not int or entry["min_orders"] < 2:
            raise ValueError("nightly paper needs at least two completed orders")
        paper.append(PaperJob(required_text(entry["plan"], "plan path"),
                              utc_timestamp(required_text(entry["start"], "paper start")),
                              read_source(entry["source"]), entry["min_orders"]))
    if len({job.name for job in jobs}) != len(jobs):
        raise ValueError("nightly job names must be distinct")
    if not jobs and not confirmations and not paper:
        raise ValueError("configure at least one discovery job, confirmation plan, or paper campaign")
    if len({entry.plan for entry in paper}) != len(paper):
        raise ValueError("nightly paper plan paths must be distinct")
    return NightlyConfig(slug(data["name"], "nightly name"), tuple(jobs), tuple(confirmations), tuple(paper))
