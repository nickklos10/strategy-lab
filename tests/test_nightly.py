import io
import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from strategy_lab.backtest import Bar, Costs
from strategy_lab.bar_csv import read_bars, write_bars
from strategy_lab.cli import main
from strategy_lab.confirmation_plan import Plan, Policy, save_plan
from strategy_lab.nightly import run_nightly, slot_lock
from strategy_lab.nightly_config import StockSource
from strategy_lab.snapshots import save_snapshot
from strategy_lab.strategies import Candidate

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
UTC = timezone.utc
DAY = date(2025, 2, 1)
NOW = datetime(2025, 5, 10, tzinfo=UTC)


class NightlyTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "store"
        self.config = self.root / "research.json"
        self.bars = read_bars((EXAMPLES / "synthetic_research_bars.csv").read_bytes())
        self.spec = (EXAMPLES / "strategy_search.json").read_bytes()
        (self.root / "spec.json").write_bytes(self.spec)
        (self.root / "bars.csv").write_bytes(write_bars(self.bars))
        self.sessions = self.root / "sessions.csv"
        self.sessions.write_text(
            "open_time,close_time\n" + "".join(
                f"{bar.open_time.isoformat()},{bar.close_time.isoformat()}\n" for bar in self.bars
            ),
            encoding="utf-8",
        )
        self.job = {
            "name": "equity",
            "spec": "spec.json",
            "initial_cash": "10000",
            "costs": {"fee_bps": "10", "slippage_bps": "5"},
            "source": {
                "type": "stocks", "symbol": "SYNTH", "feed": "test-feed", "adjustment": "raw",
                "bars": "bars.csv", "sessions": "sessions.csv",
            },
        }

    def write_config(self, jobs, confirmations=()):
        self.config.write_text(json.dumps({
            "schema_version": 1, "name": "fixture", "jobs": jobs, "confirmations": list(confirmations),
        }), encoding="utf-8")

    def run_slot(self, day=DAY):
        return run_nightly(self.config, self.store, day, now=NOW)

    def test_resumes_search_failure_from_pinned_snapshot_and_spec(self):
        self.write_config([self.job])
        with patch("strategy_lab.nightly.discovery_report", side_effect=ValueError("temporary search error")):
            directory, first = self.run_slot()
        failed, = first["discovery"]
        self.assertEqual(failed["status"], "search_error")
        self.assertIn("Search failure", (directory / "brief.md").read_text(encoding="utf-8"))
        self.assertTrue((directory / "jobs/equity/snapshot.json").exists())

        (self.root / "bars.csv").unlink()
        (self.root / "spec.json").write_text("changed outside this slot", encoding="utf-8")
        with patch.object(StockSource, "acquire", side_effect=AssertionError("snapshot staged already")):
            _, recovered = self.run_slot()
        complete, = recovered["discovery"]
        self.assertEqual(recovered["status"], "complete")
        self.assertEqual(complete["snapshot_id"], failed["snapshot_id"])
        self.assertEqual(complete["trials"], 28)
        self.assertEqual(len(complete["selected"]), 2)

        manifest = (directory / "manifest.json").read_bytes()
        brief = (directory / "brief.md").read_bytes()
        with patch("strategy_lab.nightly.discovery_report", side_effect=AssertionError("trial report staged")):
            _, replay = self.run_slot()
        self.assertEqual(recovered, replay)
        self.assertEqual((directory / "manifest.json").read_bytes(), manifest)
        self.assertEqual((directory / "brief.md").read_bytes(), brief)

    def test_data_failure_does_not_block_other_jobs_and_can_recover(self):
        other = {**self.job, "name": "missing", "source": {**self.job["source"], "bars": "missing.csv"}}
        self.write_config([self.job, other])
        directory, failed = self.run_slot()
        results = [job["status"] for job in failed["discovery"]]
        self.assertEqual(results, ["complete", "data_error"])
        self.assertEqual(failed["status"], "failed")
        brief = (directory / "brief.md").read_text(encoding="utf-8")
        self.assertIn("Data failure", brief)
        self.assertIn("28 trials", brief)

        (self.root / "missing.csv").write_bytes(write_bars(self.bars))
        acquired = []
        original = StockSource.acquire

        def track(source, *args):
            acquired.append(source.bars)
            return original(source, *args)

        with patch.object(StockSource, "acquire", new=track):
            _, recovered = self.run_slot()
        self.assertEqual(acquired, ["missing.csv"])
        self.assertEqual(recovered["status"], "complete")
        self.assertEqual(recovered["discovery"][0], failed["discovery"][0])

    def test_reports_zero_survivors_and_sets_cli_status(self):
        descending = tuple(
            replace(bar, open_price=Decimal(150 - i), close_price=Decimal(149 - i))
            for i, bar in enumerate(self.bars)
        )
        (self.root / "bars.csv").write_bytes(write_bars(descending))
        spec = json.loads(self.spec)
        spec["families"] = [family for family in spec["families"] if family["rule"] == "momentum"]
        (self.root / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        self.write_config([self.job])
        result = io.StringIO()
        with redirect_stdout(result):
            self.assertEqual(main([
                "nightly", "--config", str(self.config), "--store", str(self.store), "--date", DAY.isoformat(),
            ]), 0)
        output = json.loads(result.getvalue())
        self.assertEqual(output["status"], "complete")
        brief = Path(output["brief"]).read_text(encoding="utf-8")
        self.assertIn("No discovery candidates survived.", brief)
        self.assertIn("4 folds stayed in cash", brief)

    def save_holdout_plan(self, start, end):
        market = {
            "asset_class": "equity", "symbol": "SYNTH", "feed": "test-feed",
            "adjustment": "raw", "interval": "1d",
        }
        plan = Plan(
            (Candidate("momentum", 1),), market, "a" * 64, "b" * 64,
            start - timedelta(days=2), start - timedelta(days=1), start, end,
            Decimal("10000"), Costs(Decimal(10), Decimal(5)), Policy(0.05, 0, 20, 2, (3,), 99, 11),
        )
        return plan, save_plan(plan, self.store)

    def test_pending_holdout_is_not_read_and_cannot_enter_discovery_raw_objects(self):
        start = datetime(2025, 1, 25, tzinfo=UTC)
        _, plan_path = self.save_holdout_plan(start, start + timedelta(days=30))
        self.write_config([self.job], [{"plan": str(plan_path), "snapshot": "missing-holdout.json"}])
        with patch("strategy_lab.nightly.confirm_report", side_effect=AssertionError("holdout opened early")):
            _, blocked = self.run_slot()
            self.assertEqual(blocked["confirmations"][0]["status"], "pending")
            self.assertEqual(blocked["discovery"][0]["status"], "data_error")
            self.assertIn("protected confirmation", blocked["discovery"][0]["error"])
            self.assertFalse((self.store / "raw").exists())

            (self.root / "bars.csv").write_bytes(write_bars(tuple(bar for bar in self.bars if bar.open_time < start)))
            _, recovered = self.run_slot()
        self.assertEqual(recovered["status"], "complete")
        self.assertEqual(recovered["discovery"][0]["used_cutoff"], start.isoformat())
        self.assertEqual(recovered["discovery"][0]["bar_count"], 24)

    def test_mature_confirmation_reuses_result_and_reports_no_passes(self):
        start = datetime(2025, 2, 1, tzinfo=UTC)
        end = start + timedelta(days=30)
        plan, path = self.save_holdout_plan(start, end)
        prices = tuple(
            Bar(start + timedelta(days=i), start + timedelta(days=i + 1),
                Decimal(100 - i), Decimal(99 - i))
            for i in range(-3, 30)
        )
        snapshot = save_snapshot(self.store, prices, market=plan.market, coverage={}, sources=[])
        self.write_config([], [{"plan": str(path), "snapshot": str(snapshot.manifest)}])
        directory, run = self.run_slot(end.date())
        entry, = run["confirmations"]
        self.assertEqual(entry["status"], "complete")
        self.assertEqual(entry["report"]["candidates"][0]["status"], "insufficient_fills")
        self.assertIn("No confirmed candidates passed.", (directory / "brief.md").read_text(encoding="utf-8"))
        self.assertEqual(self.run_slot(end.date())[1], run)

    def test_rejects_duplicate_workers_future_slots_and_config_drift(self):
        self.write_config([self.job])
        directory = self.store / "runs/fixture" / DAY.isoformat()
        with slot_lock(directory), self.assertRaisesRegex(ValueError, "already running"):
            self.run_slot()
        with self.assertRaisesRegex(ValueError, "UTC cutoff"):
            self.run_slot(NOW.date() + timedelta(days=1))
        self.run_slot()
        self.write_config([{**self.job, "initial_cash": "20000"}])
        with self.assertRaisesRegex(ValueError, "config changed"):
            self.run_slot()
