"""Freeze the candidates, data boundary, and inference policy before confirmation."""

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .backtest import Costs
from .bar_csv import read_bars, utc_timestamp
from .snapshots import VerifiedSnapshot, put_immutable, sha256
from .strategies import RULES, Candidate, strict_object, with_fields

BENCHMARK = "buy_and_hold_within_each_period"
METHOD = "stationary_bootstrap_romano_wolf_stepdown_v1"


@dataclass(frozen=True)
class Policy:
    alpha: float
    min_edge_bps: float
    min_observations: int
    min_fills: int
    block_lengths: tuple[int, ...]
    resamples: int
    seed: int

    def __post_init__(self) -> None:
        if (
            type(self.alpha) not in (int, float) or not 0 < self.alpha < 1
            or type(self.min_edge_bps) not in (int, float)
            or not math.isfinite(self.min_edge_bps) or self.min_edge_bps < 0
        ):
            raise ValueError("alpha must be between zero and one and minimum edge must be finite and nonnegative")
        for name, minimum in (("min_observations", 2), ("min_fills", 1), ("resamples", 2), ("seed", 0)):
            value = getattr(self, name)
            if type(value) is not int or value < minimum:
                raise ValueError(f"{name} must be an integer >= {minimum}")
        if 1 / (self.resamples + 1) > self.alpha:
            raise ValueError("resample count is too low to resolve alpha")
        if not self.block_lengths or any(
            type(length) is not int or not 1 <= length < self.min_observations
            for length in self.block_lengths
        ):
            raise ValueError("block lengths must be positive integers below the minimum observation count")
        if len(set(self.block_lengths)) != len(self.block_lengths):
            raise ValueError("block lengths must be distinct")


@dataclass(frozen=True)
class Plan:
    candidates: tuple[Candidate, ...]
    market: dict[str, str]
    discovery_report_sha256: str
    discovery_snapshot_id: str
    discovery_last_close: datetime
    frozen_at: datetime
    start: datetime
    end: datetime
    initial_cash: Decimal
    costs: Costs
    policy: Policy

    def __post_init__(self) -> None:
        if not self.candidates or len(set(self.candidates)) != len(self.candidates):
            raise ValueError("confirmation needs a non-empty set of distinct selected candidates")
        if not isinstance(self.market, dict) or not all(
            isinstance(self.market.get(field), str) and self.market[field]
            for field in ("asset_class", "symbol", "interval", "adjustment")
        ):
            raise ValueError("confirmation needs valid frozen market metadata")
        if not self.initial_cash.is_finite() or self.initial_cash <= 0:
            raise ValueError("initial cash must be finite and positive")
        dates = (self.discovery_last_close, self.frozen_at, self.start, self.end)
        if any(value.utcoffset() is None for value in dates):
            raise ValueError("confirmation dates must include a timezone")
        if not self.discovery_last_close <= self.frozen_at <= self.start < self.end:
            raise ValueError("freeze must follow discovery and precede the confirmation window")


def market_identity(market: dict[str, str]) -> dict[str, str]:
    # Binance transports deliver the same Spot venue bars. Equity feed is part of the identity.
    if market.get("asset_class") == "crypto" and market.get("venue") == "binance_spot":
        return {key: value for key, value in market.items() if key != "feed"}
    return market.copy()


def parse_candidate(raw: object) -> Candidate:
    data = with_fields(raw, {"rule", "lookback"}, "selected candidate")
    rule, lookback = data["rule"], data["lookback"]
    if not isinstance(rule, str) or rule not in RULES or type(lookback) is not int or lookback < 1:
        raise ValueError("invalid selected strategy rule or lookback")
    return Candidate(rule, lookback)


def parse_costs(raw: object) -> Costs:
    data = with_fields(raw, {"fee_bps", "slippage_bps"}, "costs")
    return Costs(Decimal(str(data["fee_bps"])), Decimal(str(data["slippage_bps"])))


def freeze(
    report_bytes: bytes,
    snapshot: VerifiedSnapshot,
    *,
    frozen_at: datetime,
    start: datetime,
    end: datetime,
    policy: Policy,
) -> Plan:
    report = json.loads(report_bytes, object_pairs_hook=strict_object)
    if not isinstance(report, dict) or report.get("schema_version") != 1 or report.get("benchmark") != BENCHMARK:
        raise ValueError("expected a walk-forward discovery report")
    if report.get("snapshot_id") != snapshot.snapshot_id or report.get("bars_sha256") != sha256(snapshot.raw_bars):
        raise ValueError("walk-forward report does not match the supplied discovery snapshot")

    bars = read_bars(snapshot.raw_bars)
    folds = report.get("folds")
    if not bars or report.get("bar_count") != len(bars) or not isinstance(folds, list):
        raise ValueError("walk-forward report has invalid discovery coverage")
    candidates = set()
    for fold in folds:
        if not isinstance(fold, dict) or "selected" not in fold:
            raise ValueError("walk-forward report is missing fold selections")
        if fold["selected"] is not None:
            candidate = parse_candidate(fold["selected"])
            trials = fold.get("trials")
            if not isinstance(trials, list) or not any(
                isinstance(trial, dict) and trial.get("candidate") == asdict(candidate)
                and "rejection" in trial and trial["rejection"] is None
                for trial in trials
            ):
                raise ValueError("walk-forward selection must match an eligible recorded trial")
            candidates.add(candidate)
    return Plan(
        candidates=tuple(sorted(candidates, key=lambda c: (c.rule, c.lookback))),
        market=market_identity(snapshot.market),
        discovery_report_sha256=sha256(report_bytes),
        discovery_snapshot_id=snapshot.snapshot_id,
        discovery_last_close=bars[-1].close_time,
        frozen_at=frozen_at,
        start=start,
        end=end,
        initial_cash=Decimal(str(report.get("initial_cash"))),
        costs=parse_costs(report.get("costs")),
        policy=policy,
    )


def encode_plan_value(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"unsupported confirmation plan value: {type(value).__name__}")


def save_plan(plan: Plan, store: Path) -> Path:
    document = {"schema_version": 1, "method": METHOD, "benchmark": BENCHMARK, **asdict(plan)}
    payload = (json.dumps(document, default=encode_plan_value, indent=2, sort_keys=True) + "\n").encode()
    path = store / "confirmation_plans" / f"{sha256(payload)}.json"
    put_immutable(path, payload)
    return path


def read_plan(path: Path) -> Plan:
    payload = path.read_bytes()
    if path.stem != sha256(payload):
        raise ValueError("confirmation plan path does not match its content hash")
    document = with_fields(
        json.loads(payload, object_pairs_hook=strict_object),
        {"schema_version", "method", "benchmark", *Plan.__dataclass_fields__},
        "confirmation plan",
    )
    if (document.pop("schema_version") != 1 or document.pop("method") != METHOD
            or document.pop("benchmark") != BENCHMARK):
        raise ValueError("unsupported confirmation plan")
    settings = with_fields(document["policy"], set(Policy.__dataclass_fields__), "confirmation policy")
    if not isinstance(settings["block_lengths"], list) or not isinstance(document["candidates"], list):
        raise ValueError("confirmation plan needs a candidate list and a block length list")
    settings["block_lengths"] = tuple(settings["block_lengths"])
    document["policy"] = Policy(**settings)
    document["costs"] = parse_costs(document["costs"])
    document["candidates"] = tuple(parse_candidate(item) for item in document["candidates"])
    document["initial_cash"] = Decimal(str(document["initial_cash"]))
    for field in ("discovery_last_close", "frozen_at", "start", "end"):
        if not isinstance(document[field], str):
            raise ValueError(f"confirmation {field} must be an ISO 8601 timestamp")
        document[field] = utc_timestamp(document[field])
    return Plan(**document)
