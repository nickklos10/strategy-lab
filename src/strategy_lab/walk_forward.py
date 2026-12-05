"""Select on training slices, then evaluate each frozen choice on later bars."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from itertools import pairwise
from statistics import median

from .backtest import ACCOUNTING_CONTEXT, ZERO, Bar, CloseSignal, Costs, Result, check_bar_order, run_backtest
from .strategies import Candidate, SearchSpec, build_signal


@dataclass(frozen=True)
class Span:
    start: int
    stop: int


@dataclass(frozen=True)
class Period:
    start_index: int
    stop_index_exclusive: int
    first_open: datetime
    last_close: datetime


@dataclass(frozen=True)
class Trial:
    candidate: Candidate
    validation_net_returns: tuple[Decimal, ...]
    validation_fill_counts: tuple[int, ...]
    median_excess_return: Decimal
    neighbors: tuple[int, ...]
    neighborhood_median_excess: Decimal
    positive_neighbors: int
    rejection: str | None


@dataclass(frozen=True)
class Fold:
    train: Period
    validation: tuple[Period, ...]
    validation_benchmark_returns: tuple[Decimal, ...]
    trials: tuple[Trial, ...]
    selected: Candidate | None
    test: Period
    strategy: Result
    benchmark: Result
    test_excess_return: Decimal


@dataclass(frozen=True)
class Evaluation:
    folds: tuple[Fold, ...]
    unused_tail_bars: int


def rolling_windows(size: int, spec: SearchSpec) -> Iterator[tuple[Span, Span]]:
    windows = spec.windows
    first_test = windows.train_bars + windows.gap_bars
    for test_start in range(first_test, size - windows.test_bars + 1, windows.test_bars):
        train_stop = test_start - windows.gap_bars
        yield Span(train_stop - windows.train_bars, train_stop), Span(
            test_start, test_start + windows.test_bars
        )


def validation_windows(size: int, warmup: int, count: int) -> tuple[Span, ...]:
    width, extra = divmod(size - warmup, count)
    bounds = [warmup + i * width + min(i, extra) for i in range(count + 1)]
    return tuple(Span(start, stop) for start, stop in pairwise(bounds))


def period(bars: tuple[Bar, ...], span: Span) -> Period:
    return Period(span.start, span.stop, bars[span.start].open_time, bars[span.stop - 1].close_time)


def always_long(_bar: Bar, _previous: Bar | None) -> bool:
    return True


def stay_in_cash(_bar: Bar, _previous: Bar | None) -> bool:
    return False


@dataclass(frozen=True)
class Execution:
    warmup_bars: int
    initial_cash: Decimal
    costs: Costs

    def run(self, bars: tuple[Bar, ...], span: Span, signal: CloseSignal) -> Result:
        return run_backtest(
            bars[span.start:span.stop],
            signal,
            warmup=bars[span.start - self.warmup_bars:span.start],
            initial_cash=self.initial_cash,
            costs=self.costs,
        )


def evaluate_grid(
    train: tuple[Bar, ...],
    spec: SearchSpec,
    windows: tuple[Span, ...],
    benchmark: tuple[Decimal, ...],
    execution: Execution,
) -> tuple[Trial, ...]:
    trials = []
    for family in spec.families:
        candidates = [Candidate(family.rule, lookback) for lookback in family.lookbacks]
        returns = []
        fills = []
        for candidate in candidates:
            net = []
            counts = []
            for window in windows:
                result = execution.run(train, window, build_signal(candidate))
                net.append(result.total_return)
                counts.append(len(result.fills))
            returns.append(tuple(net))
            fills.append(tuple(counts))
        scores = [
            median(result - passive for result, passive in zip(net, benchmark, strict=True))
            for net in returns
        ]
        active_positive = [score > ZERO and any(counts) for score, counts in zip(scores, fills, strict=True)]
        for index, candidate in enumerate(candidates):
            lo = max(0, index - 1)
            hi = index + 2
            neighborhood = scores[lo:hi]
            positive = sum(active_positive[lo:hi])
            rejection = None
            if not any(fills[index]):
                rejection = "no_validation_fills"
            elif scores[index] <= ZERO:
                rejection = "non_positive_validation_excess"
            elif 2 * positive <= len(neighborhood):
                rejection = "insufficient_positive_neighbors"
            trials.append(Trial(
                candidate=candidate,
                validation_net_returns=returns[index],
                validation_fill_counts=fills[index],
                median_excess_return=scores[index],
                neighbors=family.lookbacks[lo:hi],
                neighborhood_median_excess=median(neighborhood),
                positive_neighbors=positive,
                rejection=rejection,
            ))
    return tuple(trials)


def select_candidate(trials: tuple[Trial, ...]) -> Candidate | None:
    winner = min(
        (trial for trial in trials if trial.rejection is None),
        key=lambda trial: (
            -trial.neighborhood_median_excess,
            -trial.median_excess_return,
            trial.candidate.rule,
            trial.candidate.lookback,
        ),
        default=None,
    )
    return winner.candidate if winner is not None else None


def walk_forward(
    bars: tuple[Bar, ...], spec: SearchSpec, *, initial_cash: Decimal, costs: Costs
) -> Evaluation:
    """Use only each training slice to select one candidate for its next test fold."""
    config = spec.windows
    if len(bars) < config.train_bars + config.gap_bars + config.test_bars:
        raise ValueError("dataset needs one full train, gap, and test window")
    for previous, current in pairwise(bars):
        check_bar_order(previous, current)

    execution = Execution(spec.warmup_bars, initial_cash, costs)
    folds = []
    windows = validation_windows(config.train_bars, execution.warmup_bars, config.validation_folds)
    with localcontext(ACCOUNTING_CONTEXT):
        for train, test in rolling_windows(len(bars), spec):
            training = bars[train.start:train.stop]
            passive = tuple(execution.run(training, window, always_long).total_return for window in windows)
            trials = evaluate_grid(training, spec, windows, passive, execution)
            selected = select_candidate(trials)

            signal = build_signal(selected) if selected is not None else stay_in_cash
            strategy = execution.run(bars, test, signal)
            benchmark = execution.run(bars, test, always_long)
            folds.append(Fold(
                train=period(bars, train),
                validation=tuple(
                    period(bars, Span(train.start + window.start, train.start + window.stop))
                    for window in windows
                ),
                validation_benchmark_returns=passive,
                trials=trials,
                selected=selected,
                test=period(bars, test),
                strategy=strategy,
                benchmark=benchmark,
                test_excess_return=strategy.total_return - benchmark.total_return,
            ))
    return Evaluation(tuple(folds), len(bars) - folds[-1].test.stop_index_exclusive)
