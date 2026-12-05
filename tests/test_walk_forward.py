import hashlib
import json
import subprocess
import sys
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from strategy_lab.backtest import Costs, run_backtest
from strategy_lab.bar_csv import read_bars
from strategy_lab.strategies import Candidate, read_search_spec
from strategy_lab.walk_forward import always_long, walk_forward

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
BARS_PATH = EXAMPLES / "synthetic_research_bars.csv"
SPEC_PATH = EXAMPLES / "strategy_search.json"
FEES = Costs(Decimal(10), Decimal(5))
CASH = Decimal(10000)


class WalkForwardTest(unittest.TestCase):
    def setUp(self):
        self.bars = read_bars(BARS_PATH.read_bytes())
        self.spec = read_search_spec(SPEC_PATH.read_bytes())

    def evaluate(self, bars=None, spec=None):
        return walk_forward(
            self.bars if bars is None else bars, self.spec if spec is None else spec,
            initial_cash=CASH, costs=FEES,
        )

    def test_windows_are_disjoint_and_attempts_are_complete(self):
        result = self.evaluate()
        expected = {
            Candidate(family.rule, lookback)
            for family in self.spec.families
            for lookback in family.lookbacks
        }
        self.assertEqual(result.unused_tail_bars, 1)
        self.assertEqual(len(result.folds), 4)
        self.assertEqual(
            [fold.selected for fold in result.folds],
            [Candidate("breakout", 2), Candidate("momentum", 1), None, None],
        )
        for index, fold in enumerate(result.folds):
            with self.subTest(fold=index):
                self.assertEqual(fold.train.stop_index_exclusive + 1, fold.test.start_index)
                if index:
                    self.assertEqual(result.folds[index - 1].test.stop_index_exclusive, fold.test.start_index)
                self.assertEqual(fold.validation[0].start_index, fold.train.start_index + 4)
                self.assertEqual(fold.validation[-1].stop_index_exclusive, fold.train.stop_index_exclusive)
                self.assertEqual({trial.candidate for trial in fold.trials}, expected)
                self.assertEqual(len(fold.trials), len(expected))
                self.assertTrue(all(len(trial.validation_net_returns) == 2 for trial in fold.trials))

    def test_mutating_test_prices_leaves_training_choice_and_scores_unchanged(self):
        first = self.evaluate().folds[0]
        modified = tuple(
            replace(bar, open_price=Decimal(60), close_price=Decimal(200 + 10 * (i - first.test.start_index)))
            if first.test.start_index <= i < first.test.stop_index_exclusive else bar
            for i, bar in enumerate(self.bars)
        )
        changed = self.evaluate(modified).folds[0]
        self.assertEqual(first.trials, changed.trials)
        self.assertEqual(first.selected, changed.selected)
        self.assertNotEqual(first.test_excess_return, changed.test_excess_return)
        self.assertEqual(first.strategy.fills[0].decision_time, self.bars[first.test.start_index - 1].close_time)
        self.assertEqual(first.strategy.fills[0].execution_time, first.test.first_open)

        def leaky_choice(bars):
            # Deliberately include the real test prices in a shifted training slice.
            shifted = bars[:8] + bars[first.test.start_index:22]
            return self.evaluate(shifted).folds[0].selected

        self.assertNotEqual(leaky_choice(self.bars), leaky_choice(modified))

    def test_isolated_winner_is_rejected(self):
        fold = self.evaluate().folds[2]
        isolated = next(trial for trial in fold.trials if trial.candidate == Candidate("momentum", 1))
        self.assertGreater(isolated.median_excess_return, 0)
        self.assertEqual(isolated.neighbors, (1, 2))
        self.assertEqual(isolated.rejection, "insufficient_positive_neighbors")
        self.assertIsNone(fold.selected)
        self.assertEqual(fold.strategy.fills, ())
        self.assertEqual(fold.strategy.final_equity, CASH)

    def test_no_fill_candidates_cannot_qualify_against_a_falling_benchmark(self):
        descending = tuple(
            replace(bar, open_price=Decimal(100 - i), close_price=Decimal(99 - i))
            for i, bar in enumerate(self.bars)
        )
        spec = replace(self.spec, families=tuple(f for f in self.spec.families if f.rule == "momentum"))
        fold = self.evaluate(descending, spec).folds[0]
        self.assertIsNone(fold.selected)
        self.assertTrue(all(trial.median_excess_return > 0 for trial in fold.trials))
        self.assertTrue(all(trial.rejection == "no_validation_fills" for trial in fold.trials))

    def test_warmup_never_trades_and_first_scored_open_has_a_causal_signal(self):
        warmup = self.bars[:4]
        scored = self.bars[4:6]
        result = run_backtest(scored, always_long, warmup=warmup, initial_cash=CASH, costs=FEES)
        self.assertEqual(len(result.equity_curve), len(scored))
        self.assertEqual(len(result.fills), 1)
        self.assertEqual(result.fills[0].decision_time, warmup[-1].close_time)
        self.assertEqual(result.fills[0].execution_time, scored[0].open_time)
        self.assertEqual(result.fills[0].reference_price, scored[0].open_price)

    def test_insufficient_or_out_of_order_data_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "one full train"):
            self.evaluate(self.bars[:16])
        with self.assertRaisesRegex(ValueError, "chronological"):
            self.evaluate(self.bars[:-1] + (self.bars[0],))

    def test_strategy_spec_disallows_generated_code_and_ambiguous_grids(self):
        with self.assertRaisesRegex(ValueError, "duplicate key"):
            read_search_spec(b'{"families":[],"families":[]}')
        for patch, expected in (
            ({"rule": "next_close"}, "unknown strategy rule"),
            ({"expression": "next_close > close"}, "exactly these fields"),
            ({"lookbacks": [1, 1]}, "distinct positive integer lookbacks"),
            ({"lookbacks": [1, True]}, "distinct positive integer lookbacks"),
            ({"lookbacks": [1, 11]}, "after warmup"),
        ):
            with self.subTest(patch=patch), self.assertRaisesRegex(ValueError, expected):
                data = json.loads(SPEC_PATH.read_bytes())
                data["families"][0].update(patch)
                read_search_spec(json.dumps(data).encode())

    def test_cli_report_is_reproducible_and_traceable(self):
        command = [
            sys.executable, "-m", "strategy_lab", "walk-forward", str(BARS_PATH),
            "--spec", str(SPEC_PATH), "--fee-bps", "10", "--slippage-bps", "5",
        ]
        first = subprocess.run(command, capture_output=True, check=True)
        replay = subprocess.run(command, capture_output=True, check=True)
        self.assertEqual(first.stdout, replay.stdout)
        report = json.loads(first.stdout)
        self.assertEqual(report["spec_sha256"], hashlib.sha256(SPEC_PATH.read_bytes()).hexdigest())
        self.assertEqual(report["bars_sha256"], hashlib.sha256(BARS_PATH.read_bytes()).hexdigest())
        self.assertEqual(sum(len(fold["trials"]) for fold in report["folds"]), 28)
        self.assertEqual(sum(len(fold["validation"]) for fold in report["folds"]), 8)
