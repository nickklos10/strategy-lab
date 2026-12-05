"""Evaluate frozen candidates on one fully observed confirmation window."""

from bisect import bisect_left
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal, localcontext
from itertools import pairwise

import numpy as np

from .backtest import ACCOUNTING_CONTEXT, ONE, Bar, Result, check_bar_order, run_backtest
from .bar_csv import read_bars
from .block_bootstrap import joint_block_test
from .confirmation_plan import BENCHMARK, METHOD, Plan, market_identity
from .snapshots import VerifiedSnapshot
from .strategies import build_signal
from .walk_forward import always_long


def session_returns(result: Result, initial_cash: Decimal) -> tuple[Decimal, ...]:
    previous = initial_cash
    returns = []
    for point in result.equity_curve:
        returns.append(point.equity / previous - ONE)
        previous = point.equity
    return tuple(returns)


def confirmation_window(
    bars: tuple[Bar, ...], plan: Plan
) -> tuple[tuple[Bar, ...], tuple[Bar, ...]]:
    for previous, current in pairwise(bars):
        check_bar_order(previous, current)
    opening = bisect_left(bars, plan.start, key=lambda bar: bar.open_time)
    stop = bisect_left(bars, plan.end, key=lambda bar: bar.open_time)
    window = bars[opening:stop]
    if not window or window[0].open_time != plan.start or window[-1].close_time != plan.end:
        raise ValueError("snapshot must cover the exact frozen confirmation open and close")
    if len(window) < plan.policy.min_observations:
        raise ValueError("confirmation window has fewer observations than the frozen minimum")
    lookback = 1 + max(candidate.lookback for candidate in plan.candidates)
    if opening < lookback:
        raise ValueError("confirmation snapshot needs earlier bars to warm up the frozen candidates")
    return bars[opening - lookback:opening], window


def confirm(plan: Plan, snapshot: VerifiedSnapshot, *, now: datetime) -> dict:
    if now.utcoffset() is None or now < plan.end:
        raise ValueError("confirmation window must finish before it can be scored")
    if market_identity(snapshot.market) != plan.market:
        raise ValueError("confirmation snapshot and discovery describe different markets or feeds")
    warmup, window = confirmation_window(read_bars(snapshot.raw_bars), plan)
    benchmark = run_backtest(
        window, always_long, warmup=warmup, costs=plan.costs, initial_cash=plan.initial_cash
    )
    strategies = [
        run_backtest(
            window, build_signal(candidate), warmup=warmup, costs=plan.costs, initial_cash=plan.initial_cash
        )
        for candidate in plan.candidates
    ]
    with localcontext(ACCOUNTING_CONTEXT):
        reference = session_returns(benchmark, plan.initial_cash)
        effects = np.column_stack([
            [float(net - passive) for net, passive in zip(
                session_returns(strategy, plan.initial_cash), reference, strict=True
            )]
            for strategy in strategies
        ])

    policy = plan.policy
    tests = joint_block_test(
        effects,
        block_lengths=policy.block_lengths,
        resamples=policy.resamples,
        seed=policy.seed,
        alpha=policy.alpha,
        min_edge=policy.min_edge_bps / 10_000,
    )
    results = []
    for index, (candidate, strategy) in enumerate(zip(plan.candidates, strategies, strict=True)):
        primary = tests[0].effects[index]
        if len(strategy.fills) < policy.min_fills:
            status = "insufficient_fills"
        elif primary.adjusted_p is None:
            status = "inconclusive_variance"
        elif primary.adjusted_p > policy.alpha:
            status = "not_significant"
        elif any(
            test.effects[index].adjusted_p is None or test.effects[index].adjusted_p > policy.alpha
            for test in tests[1:]
        ):
            status = "sensitive_to_block_length"
        else:
            status = "passed"
        results.append({
            "candidate": asdict(candidate),
            "status": status,
            "fill_count": len(strategy.fills),
            "net_total_return": str(strategy.total_return),
            "by_block_length": [
                {"block_length": test.block_length, **asdict(test.effects[index])} for test in tests
            ],
        })
    return {
        "schema_version": 1,
        "method": METHOD,
        "numpy_version": np.__version__,
        "benchmark": BENCHMARK,
        "discovery_snapshot_id": plan.discovery_snapshot_id,
        "confirmation_snapshot_id": snapshot.snapshot_id,
        "confirmation_feed": snapshot.market.get("feed"),
        "window_start": plan.start.isoformat(),
        "window_end": plan.end.isoformat(),
        "observation_count": len(window),
        "benchmark_total_return": str(benchmark.total_return),
        "policy": asdict(policy),
        "monte_carlo_resolution": 1 / (policy.resamples + 1),
        "family_tests": [{"block_length": test.block_length, "global_p": test.global_p} for test in tests],
        "candidates": results,
    }
