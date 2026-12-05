"""Declarative, close-based strategy rules and their allowed parameter grids."""

import json
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal

from .backtest import Bar, CloseSignal

Rule = Callable[[Decimal, deque[Decimal]], bool]


def momentum(close: Decimal, history: deque[Decimal]) -> bool:
    return close > history[0]


def breakout(close: Decimal, history: deque[Decimal]) -> bool:
    return close > max(history)


def mean_reversion(close: Decimal, history: deque[Decimal]) -> bool:
    return close * len(history) < sum(history)


RULES: dict[str, Rule] = {
    "momentum": momentum,
    "breakout": breakout,
    "mean_reversion": mean_reversion,
}


@dataclass(frozen=True)
class Candidate:
    rule: str
    lookback: int


@dataclass(frozen=True)
class Family:
    rule: str
    hypothesis: str
    lookbacks: tuple[int, ...]


@dataclass(frozen=True)
class Windows:
    train_bars: int
    test_bars: int
    validation_folds: int
    gap_bars: int


@dataclass(frozen=True)
class SearchSpec:
    families: tuple[Family, ...]
    windows: Windows

    @property
    def warmup_bars(self) -> int:
        # A lookback of N needs N historical closes before the signal close.
        return 1 + max(family.lookbacks[-1] for family in self.families)


def build_signal(candidate: Candidate) -> CloseSignal:
    """Return a new signal that sees one close at a time."""
    rule = RULES[candidate.rule]
    history: deque[Decimal] = deque(maxlen=candidate.lookback)

    def signal(bar: Bar, _previous: Bar | None) -> bool:
        long = len(history) == candidate.lookback and rule(bar.close_price, history)
        history.append(bar.close_price)
        return long

    return signal


def strict_object(items: list[tuple[str, object]]) -> dict:
    obj: dict[str, object] = {}
    for key, value in items:
        if key in obj:
            raise ValueError(f"duplicate key in search spec: {key}")
        obj[key] = value
    return obj


def with_fields(value: object, fields: set[str], label: str) -> dict:
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError(f"{label} must contain exactly these fields: {', '.join(sorted(fields))}")
    return value


def read_search_spec(raw: bytes) -> SearchSpec:
    data = with_fields(
        json.loads(raw, object_pairs_hook=strict_object),
        {"schema_version", "windows", "families"},
        "search spec",
    )
    if type(data["schema_version"]) is not int or data["schema_version"] != 1:
        raise ValueError("unsupported search spec schema version")

    settings = with_fields(
        data["windows"], {"train_bars", "test_bars", "validation_folds", "gap_bars"}, "windows"
    )
    for field, minimum in (("train_bars", 1), ("test_bars", 1), ("validation_folds", 2), ("gap_bars", 0)):
        value = settings[field]
        if type(value) is not int or value < minimum:
            raise ValueError(f"{field} must be an integer >= {minimum}")
    windows = Windows(**settings)

    families = data["families"]
    if not isinstance(families, list) or not families:
        raise ValueError("specify at least one strategy family")
    parsed = []
    seen = set()
    for entry in families:
        family = with_fields(entry, {"rule", "hypothesis", "lookbacks"}, "strategy family")
        rule, hypothesis, lookbacks = family["rule"], family["hypothesis"], family["lookbacks"]
        if not isinstance(rule, str) or rule not in RULES:
            raise ValueError(f"unknown strategy rule: {rule!r}")
        if rule in seen:
            raise ValueError(f"duplicate strategy family: {rule}")
        seen.add(rule)
        if not isinstance(hypothesis, str) or not hypothesis.strip():
            raise ValueError(f"{rule} needs a non-empty hypothesis")
        if (
            not isinstance(lookbacks, list) or len(lookbacks) < 2
            or any(type(value) is not int or value < 1 for value in lookbacks)
            or len(set(lookbacks)) != len(lookbacks)
        ):
            raise ValueError(f"{rule} needs at least two distinct positive integer lookbacks")
        parsed.append(Family(rule, hypothesis.strip(), tuple(sorted(lookbacks))))

    spec = SearchSpec(tuple(sorted(parsed, key=lambda family: family.rule)), windows)
    if windows.train_bars - spec.warmup_bars < windows.validation_folds:
        raise ValueError("training window needs at least one scored bar per validation fold after warmup")
    return spec
