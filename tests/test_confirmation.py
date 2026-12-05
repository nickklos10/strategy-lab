import argparse
import contextlib
import io
import json
import unittest
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from strategy_lab.backtest import Bar
from strategy_lab.bar_csv import read_bars
from strategy_lab.block_bootstrap import BlockTest, Effect, bartlett_errors, joint_block_test, stepdown
from strategy_lab.cli import main
from strategy_lab.confirmation import confirm
from strategy_lab.confirmation_cli import confirm_report, freeze_report
from strategy_lab.confirmation_plan import Policy, freeze, read_plan
from strategy_lab.snapshots import save_snapshot, verify_snapshot

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
UTC = timezone.utc
MARKET = {
    "asset_class": "crypto", "venue": "binance_spot", "symbol": "SYNTH",
    "feed": "archive", "adjustment": "raw", "interval": "1d",
}
POLICY = Policy(0.05, 0, 40, 2, (5, 10), 199, 87)


class BootstrapTest(unittest.TestCase):
    def test_stepdown_matches_hand_calculated_null_and_preserves_monotonicity(self):
        null = np.array([[0.4, 2.1], [0.0, 0.0], [1.5, 0.5], [2.2, -1.1]])
        p = stepdown(np.array([2.0, 1.0]), null)
        np.testing.assert_allclose(p, [0.6, 0.6])
        np.testing.assert_allclose(stepdown(np.array([1.0, 2.0]), null[:, ::-1]), p[::-1])

    def test_bartlett_errors_match_direct_lag_weighted_autocovariances(self):
        data = np.array([[2.0, -1.0], [3.0, 4.0], [1.0, 0.0], [7.0, 7.0], [1.0, 1.0]])
        centered = data - data.mean(axis=0)
        length = 3
        long_run_variance = np.square(centered).mean(axis=0)
        for lag in range(1, length):
            covariance = (centered[lag:] * centered[:-lag]).sum(axis=0) / len(data)
            long_run_variance += 2 * (1 - lag / length) * covariance
        expected = np.sqrt(long_run_variance / len(data))
        np.testing.assert_allclose(bartlett_errors(data, data.mean(axis=0), length), expected)

    def test_dependent_constant_and_identical_columns(self):
        rng = np.random.default_rng(331)
        raw = rng.normal(0, 0.01, 350)
        for i in range(1, len(raw)):
            raw[i] += 0.4 * raw[i - 1]
        excess = raw - raw.mean() + 0.004
        data = np.column_stack([excess, excess, np.zeros_like(excess)])
        options = dict(block_lengths=(5, 10), resamples=399, seed=89, alpha=0.05, min_edge=0.001)
        runs = joint_block_test(data, **options)
        self.assertEqual(runs, joint_block_test(data, **options))
        for test in runs:
            self.assertEqual(test.effects[0], test.effects[1])
            self.assertLessEqual(test.effects[0].adjusted_p, 0.05)
            self.assertIsNone(test.effects[2].adjusted_p)
            self.assertEqual(test.global_p, test.effects[0].adjusted_p)
            self.assertGreaterEqual(test.global_p, 1 / 400)

    def test_nonzero_economic_threshold_is_enforced(self):
        values = np.resize(np.array([-0.01, 0.007, 0.003, 0.005, -0.005]), 210)
        positive = values + 0.002
        data = np.column_stack([positive])
        report, = joint_block_test(
            data, block_lengths=(5,), resamples=199, seed=8, alpha=0.05, min_edge=0.004
        )
        self.assertGreater(report.effects[0].mean_excess, 0)
        self.assertGreater(report.effects[0].adjusted_p, 0.05)


class ConfirmationTest(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Path(root.name)
        discovery_bars = read_bars((EXAMPLES / "synthetic_research_bars.csv").read_bytes())
        self.discovery = save_snapshot(self.store, discovery_bars, market=MARKET, coverage={}, sources=[])
        self.frozen_at = datetime(2025, 1, 31, 12, tzinfo=UTC)
        self.start = datetime(2025, 2, 1, tzinfo=UTC)
        self.end = self.start + timedelta(days=60)
        self.report_path = self.store / "discovery.json"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(main([
                "walk-forward", "--snapshot", str(self.discovery.manifest),
                "--spec", str(EXAMPLES / "strategy_search.json"), "--fee-bps", "10", "--slippage-bps", "5",
            ]), 0)
        self.report_path.write_text(stdout.getvalue(), encoding="utf-8")

    def register(self):
        args = argparse.Namespace(
            report=self.report_path, discovery_snapshot=self.discovery.manifest,
            start=self.start.isoformat(), end=self.end.isoformat(), store=self.store,
            **asdict(POLICY),
        )
        frozen = freeze_report(args, self.frozen_at)
        plan_path = Path(frozen["plan"])
        self.assertEqual(plan_path.stem, frozen["plan_id"])
        self.assertEqual(frozen["candidate_count"], 2)
        return plan_path

    def make_holdout(self, *, count=60, extra=0, market=None, price_offset=0, before=3):
        pattern = [102, 104, 107, 106, 102, 97, 93, 98, 100]
        bars = tuple(
            Bar(self.start + timedelta(days=i), self.start + timedelta(days=i + 1),
                Decimal(pattern[(i - 1) % len(pattern)]),
                Decimal(pattern[i % len(pattern)] + price_offset))
            for i in range(-before, count + extra)
        )
        return save_snapshot(
            self.store, bars, market=market or {**MARKET, "feed": "rest"}, coverage={}, sources=[]
        )

    def test_preregistered_cli_plan_replays_and_refuses_another_snapshot(self):
        plan_path = self.register()
        plan = read_plan(plan_path)
        self.assertEqual(plan.start, self.start)
        self.assertEqual(plan.policy, POLICY)
        self.assertEqual(plan.costs.fee_bps, Decimal(10))
        holdout = self.make_holdout(extra=2)
        args = argparse.Namespace(plan=plan_path, snapshot=holdout.manifest)
        with self.assertRaisesRegex(ValueError, "must finish"):
            confirm_report(args, self.end - timedelta(seconds=1))
        self.assertFalse((self.store / "confirmation_results").exists())

        first = confirm_report(args, self.end)
        self.assertEqual(first["observation_count"], 60)
        self.assertEqual(first["confirmation_feed"], "rest")
        self.assertEqual(len(first["candidates"]), 2)
        self.assertEqual(len(first["family_tests"]), 2)
        self.assertEqual(first, confirm_report(args, self.end + timedelta(days=1)))
        revised = self.make_holdout(price_offset=1)
        with self.assertRaisesRegex(ValueError, "already recorded"):
            confirm_report(argparse.Namespace(plan=plan_path, snapshot=revised.manifest), self.end)

    def test_plan_rejects_mismatched_discovery_and_late_freeze(self):
        report = self.report_path.read_bytes()
        snapshot = verify_snapshot(self.discovery.manifest)
        for broken, clock, expected in (
            (replace(snapshot, snapshot_id="another"), self.frozen_at, "does not match"),
            (snapshot, self.start + timedelta(seconds=1), "precede"),
            (snapshot, datetime(2025, 1, 30, tzinfo=UTC), "follow discovery"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                freeze(report, broken, frozen_at=clock, start=self.start, end=self.end, policy=POLICY)

    def test_plan_rejects_selection_missing_from_the_eligible_trial_log(self):
        report = json.loads(self.report_path.read_bytes())
        report["folds"][0]["selected"]["lookback"] = 20
        with self.assertRaisesRegex(ValueError, "eligible recorded trial"):
            freeze(json.dumps(report).encode(), verify_snapshot(self.discovery.manifest),
                   frozen_at=self.frozen_at, start=self.start, end=self.end, policy=POLICY)

    def test_coverage_warmup_and_market_cannot_change(self):
        plan = read_plan(self.register())
        equity = {"asset_class": "equity", "symbol": "SYNTH", "interval": "1d",
                  "adjustment": "raw", "feed": "different"}
        for changed, reason in (
            (self.make_holdout(count=59), "exact frozen"),
            (self.make_holdout(market=equity), "different markets"),
            (self.make_holdout(before=1), "warm up"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                confirm(plan, verify_snapshot(changed.manifest), now=self.end)

    def test_modified_plan_is_rejected_by_content_hash(self):
        path = self.register()
        document = json.loads(path.read_bytes())
        document["policy"]["alpha"] = 0.15
        path.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "content hash"):
            read_plan(path)

    def test_refuses_promotion_if_any_frozen_block_length_disagrees(self):
        plan = read_plan(self.register())
        holdout = self.make_holdout()
        good = Effect(0.002, 0.001, 0.01, 0.0001)
        weak = replace(good, adjusted_p=0.08)
        fake = (BlockTest(5, 0.01, (good, good)), BlockTest(10, 0.01, (weak, good)))
        with patch("strategy_lab.confirmation.joint_block_test", return_value=fake):
            report = confirm(plan, verify_snapshot(holdout.manifest), now=self.end)
        self.assertEqual([item["status"] for item in report["candidates"]],
                         ["sensitive_to_block_length", "passed"])
