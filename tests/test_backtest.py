import unittest
from dataclasses import replace
from decimal import Decimal, localcontext
from pathlib import Path

from strategy_lab.backtest import Costs, run_backtest
from strategy_lab.cli import buy_and_hold, momentum, read_bars

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "synthetic_bars.csv"


class BacktestTest(unittest.TestCase):
    def setUp(self):
        self.bars = read_bars(FIXTURE.read_bytes())
        self.costs = Costs(Decimal("1000"), Decimal("1000"))
        self.initial_cash = Decimal("1210")

    def run_strategy(self, bars, signal=momentum):
        return run_backtest(bars, signal, initial_cash=self.initial_cash, costs=self.costs)

    def test_round_trip_charges_both_sides_and_fills_at_next_open(self):
        result = self.run_strategy(self.bars)
        buy, sell = result.fills
        self.assertEqual((buy.side, sell.side), ("buy", "sell"))
        self.assertEqual(buy.decision_time, self.bars[1].close_time)
        self.assertEqual(buy.execution_time, self.bars[2].open_time)
        self.assertEqual(sell.decision_time, self.bars[2].close_time)
        self.assertEqual(sell.execution_time, self.bars[3].open_time)
        self.assertEqual(buy.fill_price, Decimal("110"))
        self.assertEqual(buy.quantity, Decimal("10"))
        self.assertEqual(buy.notional, Decimal("1100"))
        self.assertEqual(buy.fee, Decimal("110"))
        self.assertEqual(buy.cash_after, Decimal("0"))
        self.assertEqual(sell.fill_price, Decimal("108"))
        self.assertEqual(sell.quantity, Decimal("10"))
        self.assertEqual(sell.notional, Decimal("1080"))
        self.assertEqual(sell.fee, Decimal("108"))
        self.assertEqual(sell.cash_after, Decimal("972"))
        self.assertEqual(result.total_fees, Decimal("218"))
        self.assertEqual(result.final_equity, Decimal("972"))

    def test_benchmark_marks_open_position_at_final_close(self):
        result = self.run_strategy(self.bars, buy_and_hold)
        self.assertEqual(len(result.fills), 1)
        self.assertEqual(result.fills[0].execution_time, self.bars[2].open_time)
        self.assertEqual(result.equity_curve[-1].quantity, Decimal("10"))
        self.assertEqual(result.total_fees, Decimal("110"))
        self.assertEqual(result.final_equity, Decimal("1300"))

    def test_zero_cost_round_trip_matches_raw_price_move(self):
        self.costs = Costs(Decimal("0"), Decimal("0"))
        result = self.run_strategy(self.bars)
        self.assertEqual(result.fills[0].quantity, Decimal("12.1"))
        self.assertEqual(result.total_fees, Decimal("0"))
        self.assertEqual(result.final_equity, Decimal("1452"))

    def test_future_bars_do_not_change_prior_fills_or_equity(self):
        prefix = self.run_strategy(self.bars[:3])
        divergent_tail = replace(self.bars[3], open_price=Decimal("700"), close_price=Decimal("200"))
        full = self.run_strategy([*self.bars[:3], divergent_tail])
        self.assertEqual(prefix.fills, full.fills[:1])
        self.assertEqual(prefix.equity_curve, full.equity_curve[:3])

    def test_final_signal_waits_for_a_subsequent_bar(self):
        result = self.run_strategy(self.bars[:2])
        self.assertEqual(result.fills, ())
        self.assertEqual(result.final_equity, self.initial_cash)

    def test_calculation_ignores_callers_decimal_precision(self):
        expected = self.run_strategy(self.bars)
        with localcontext() as context:
            context.prec = 3
            actual = self.run_strategy(self.bars)
        self.assertEqual(actual, expected)

    def test_overlapping_and_out_of_order_bars_are_rejected(self):
        for bars in (self.bars[:1] * 2, tuple(reversed(self.bars))):
            with self.subTest(bars=bars), self.assertRaisesRegex(ValueError, "non-overlapping"):
                self.run_strategy(bars)

    def test_empty_bars_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "at least one bar"):
            self.run_strategy(())

    def test_invalid_costs_and_cash_are_rejected(self):
        for value in ("NaN", "-1", "10000"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "fee_bps"):
                Costs(Decimal(value), Decimal("0"))
        with self.assertRaisesRegex(ValueError, "initial cash"):
            run_backtest(self.bars, momentum, initial_cash=Decimal("0"), costs=self.costs)
