"""A single-instrument, long-or-cash reference backtest."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Context, Decimal, ROUND_HALF_EVEN, localcontext
from itertools import chain
from typing import Literal

ZERO = Decimal("0")
ONE = Decimal("1")
BASIS_POINTS = Decimal("10000")
ACCOUNTING_CONTEXT = Context(prec=34, rounding=ROUND_HALF_EVEN)


@dataclass(frozen=True)
class Bar:
    open_time: datetime
    close_time: datetime
    open_price: Decimal
    close_price: Decimal

    def __post_init__(self) -> None:
        if self.open_time.utcoffset() is None or self.close_time.utcoffset() is None:
            raise ValueError("bar timestamps must include a timezone")
        object.__setattr__(self, "open_time", self.open_time.astimezone(timezone.utc))
        object.__setattr__(self, "close_time", self.close_time.astimezone(timezone.utc))
        if self.open_time >= self.close_time:
            raise ValueError("bar open_time must precede close_time")
        for price in (self.open_price, self.close_price):
            if not price.is_finite() or price <= ZERO:
                raise ValueError("bar prices must be finite and greater than zero")


@dataclass(frozen=True)
class Costs:
    fee_bps: Decimal
    slippage_bps: Decimal

    def __post_init__(self) -> None:
        for name, rate in (("fee_bps", self.fee_bps), ("slippage_bps", self.slippage_bps)):
            if not rate.is_finite() or not ZERO <= rate < BASIS_POINTS:
                raise ValueError(f"{name} must be in [0, 10000) basis points")


@dataclass(frozen=True)
class Fill:
    side: Literal["buy", "sell"]
    decision_time: datetime
    execution_time: datetime
    reference_price: Decimal
    fill_price: Decimal
    quantity: Decimal
    notional: Decimal
    fee: Decimal
    cash_after: Decimal


@dataclass(frozen=True)
class EquityPoint:
    close_time: datetime
    cash: Decimal
    quantity: Decimal
    equity: Decimal


@dataclass(frozen=True)
class Result:
    fills: tuple[Fill, ...]
    equity_curve: tuple[EquityPoint, ...]
    final_equity: Decimal
    total_return: Decimal
    total_fees: Decimal


CloseSignal = Callable[[Bar, Bar | None], bool]


def check_bar_order(previous: Bar, current: Bar) -> None:
    if current.open_time < previous.close_time:
        raise ValueError("bars must be chronological and non-overlapping")


def model_fill(
    side: Literal["buy", "sell"], previous: Bar, current: Bar, *,
    cash: Decimal, quantity: Decimal, costs: Costs,
) -> Fill:
    """Price a full position change at the next open with the reference cost model."""
    return model_fill_at_price(
        side, previous.close_time, current.open_time, current.open_price,
        cash=cash, quantity=quantity, costs=costs,
    )


def model_fill_at_price(
    side: Literal["buy", "sell"], decision: datetime, execution: datetime, reference: Decimal, *,
    cash: Decimal, quantity: Decimal, costs: Costs,
) -> Fill:
    fee_rate = costs.fee_bps / BASIS_POINTS
    slippage = costs.slippage_bps / BASIS_POINTS
    if side == "buy":
        price = reference * (ONE + slippage)
        notional = cash / (ONE + fee_rate)
        fee = cash - notional
        quantity = notional / price
        cash_after = ZERO
    else:
        price = reference * (ONE - slippage)
        notional = quantity * price
        fee = notional * fee_rate
        cash_after = cash + notional - fee
    return Fill(side, decision, execution, reference, price, quantity, notional, fee, cash_after)


def run_backtest(
    bars: Iterable[Bar],
    signal: CloseSignal,
    *,
    initial_cash: Decimal,
    costs: Costs,
    warmup: Iterable[Bar] = (),
) -> Result:
    """Fill at the next open. Warmup updates the signal without trading or marking equity."""
    if not initial_cash.is_finite() or initial_cash <= ZERO:
        raise ValueError("initial cash must be finite and greater than zero")

    with localcontext(ACCOUNTING_CONTEXT):
        cash = initial_cash
        quantity = ZERO
        fills: list[Fill] = []
        equity_curve: list[EquityPoint] = []
        previous: Bar | None = None
        target_long = False

        timeline = chain(((bar, False) for bar in warmup), ((bar, True) for bar in bars))
        for bar, scored in timeline:
            if previous is not None:
                check_bar_order(previous, bar)
            if not scored:
                target_long = signal(bar, previous)
                previous = bar
                continue

            if previous is not None:
                if target_long and quantity == ZERO:
                    fill = model_fill("buy", previous, bar, cash=cash, quantity=quantity, costs=costs)
                    fills.append(fill)
                    cash, quantity = fill.cash_after, fill.quantity
                elif not target_long and quantity > ZERO:
                    fill = model_fill("sell", previous, bar, cash=cash, quantity=quantity, costs=costs)
                    fills.append(fill)
                    cash, quantity = fill.cash_after, ZERO

            equity = cash + quantity * bar.close_price
            equity_curve.append(EquityPoint(bar.close_time, cash, quantity, equity))
            target_long = signal(bar, previous)
            previous = bar

        if not equity_curve:
            raise ValueError("at least one bar is required")
        final_equity = equity_curve[-1].equity
        return Result(
            tuple(fills),
            tuple(equity_curve),
            final_equity,
            final_equity / initial_cash - ONE,
            sum((fill.fee for fill in fills), ZERO),
        )
