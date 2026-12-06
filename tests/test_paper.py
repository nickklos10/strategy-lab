import contextlib
import io
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from strategy_lab.backtest import Bar, Costs, run_backtest
from strategy_lab.cli import main
from strategy_lab.confirmation_plan import METHOD, Plan, Policy, save_plan
from strategy_lab.nightly import run_nightly
from strategy_lab.paper import advance, enroll, import_events, reconcile, status
from strategy_lab.bar_csv import write_bars
from strategy_lab.snapshots import save_snapshot
from strategy_lab.strategies import Candidate, build_signal

UTC = timezone.utc
DAY = timedelta(days=1)
START = datetime(2025, 3, 1, tzinfo=UTC)
CANDIDATE = Candidate("momentum", 1)
COSTS = Costs(Decimal("10"), Decimal("5"))
CASH = Decimal("1000")
MARKET = {
    "asset_class": "equity", "symbol": "SYNTH", "feed": "alpaca-sip",
    "adjustment": "raw", "interval": "1d",
}


class PaperTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.plan = Plan(
            (CANDIDATE, Candidate("breakout", 2)), MARKET,
            "a" * 64, "b" * 64, START - 45 * DAY, START - 44 * DAY,
            START - 43 * DAY, START - DAY, CASH, COSTS, Policy(0.05, 0, 30, 2, (5,), 99, 3),
        )
        self.plan_path = save_plan(self.plan, self.root)
        self.receipt = self.root / "confirmation_results" / self.plan_path.name
        self.receipt.parent.mkdir()
        self.receipt.write_text(json.dumps({
            "plan_id": self.plan_path.stem,
            "method": METHOD,
            "discovery_snapshot_id": self.plan.discovery_snapshot_id,
            "window_end": self.plan.end.isoformat(),
            "confirmation_feed": MARKET["feed"],
            "candidates": [
                {"candidate": {"rule": "momentum", "lookback": 1}, "status": "passed"},
                {"candidate": {"rule": "breakout", "lookback": 2}, "status": "not_significant"},
            ],
        }), encoding="utf-8")

    def register(self, mode="shadow", candidate=None, feed=None, *, now=START - DAY):
        campaign, = enroll(
            self.plan_path, self.root / "paper", candidate=candidate, mode=mode,
            start=START, now=now, feed=feed, min_orders=2,
        )
        return campaign

    def bars(self, end, *, start=-3, revision=0):
        closes = (108, 100, 92, 105)
        return tuple(
            Bar(START + i * DAY, START + (i + 1) * DAY,
                Decimal(closes[(i - 1) % 4]),
                Decimal(closes[i % 4] + (revision if i == 1 else 0)))
            for i in range(start, end)
        )

    def snapshot(self, end, *, start=-3, revision=0, feed=None):
        market = MARKET if feed is None else {**MARKET, "feed": feed}
        return save_snapshot(
            self.root, self.bars(end, start=start, revision=revision), market=market, coverage={}, sources=[],
        ).manifest

    @staticmethod
    def fill(order, event_id, happened_at, *, quantity, price, terminal, fee="1"):
        return {
            "id": event_id, "order_id": order["id"], "happened_at": happened_at.isoformat(),
            "kind": "fill", "quantity": quantity, "price": price, "fee": fee, "terminal": terminal,
        }

    def test_only_confirmed_candidates_enroll_and_retry_keeps_the_same_campaign(self):
        with self.assertRaisesRegex(ValueError, "passed confirmation"):
            self.register(candidate=Candidate("breakout", 2))
        with self.assertRaisesRegex(ValueError, "before the first"):
            self.register(now=START + DAY)
        campaign = self.register()
        self.assertEqual(campaign, self.register(now=START + DAY))
        self.assertEqual(status(campaign)["candidate"], {"rule": "momentum", "lookback": 1})

    def test_shadow_restarts_match_the_reference_and_need_two_observed_weeks(self):
        campaign = self.register()
        initial = advance(campaign, self.snapshot(7), now=START + 20 * DAY)
        self.assertEqual(initial["observed_calendar_days"], 7)
        self.assertIn("fewer_than_14_days_observed", initial["review_blockers"])
        next_snapshot = self.snapshot(14, start=5)
        final = advance(campaign, next_snapshot, now=START + 20 * DAY)
        self.assertEqual(final["state"], "ready_for_review")
        self.assertEqual(final, advance(campaign, next_snapshot, now=START + 21 * DAY))

        bars = self.bars(14, start=-2)
        reference = run_backtest(
            bars[2:], build_signal(CANDIDATE), warmup=bars[:2], initial_cash=CASH, costs=COSTS,
        )
        self.assertEqual(Decimal(final["equity_at_last_mark"]), reference.final_equity)
        self.assertEqual(Decimal(final["fees_paid"]), reference.total_fees)
        self.assertEqual(final["fill_count"], len(reference.fills))
        self.assertEqual(status(campaign, details=True)["fill_count"], len(reference.fills))

    def test_revised_or_disconnected_data_cannot_change_existing_state(self):
        campaign = self.register()
        first = advance(campaign, self.snapshot(4), now=START + 6 * DAY)
        with self.assertRaisesRegex(ValueError, "revises"):
            advance(campaign, self.snapshot(6, revision=1), now=START + 6 * DAY)
        with self.assertRaisesRegex(ValueError, "overlap"):
            advance(campaign, self.snapshot(6, start=4), now=START + 6 * DAY)
        with self.assertRaisesRegex(ValueError, "completed bars"):
            advance(campaign, self.snapshot(6), now=START + 5 * DAY)
        self.assertEqual(first, status(campaign))

    def test_manual_shadow_uses_same_session_quotes_and_preserves_skips(self):
        market = {**MARKET, "asset_class": "crypto", "venue": "coinbase_spot", "symbol": "BTC-USD"}
        self.plan = replace(self.plan, market=market)
        self.plan_path = save_plan(self.plan, self.root)
        receipt = json.loads(self.receipt.read_bytes())
        receipt["plan_id"] = self.plan_path.stem
        self.receipt.with_name(self.plan_path.name).write_text(json.dumps(receipt), encoding="utf-8")
        campaign = self.register("manual-shadow")
        snapshot = save_snapshot(self.root, self.bars(14), market=market, coverage={}, sources=[]).manifest

        def entry(day, *, skip=False):
            opened = START + day * DAY
            return {"session_open": opened.isoformat(), "quote": None if skip else {
                "observed_at": (opened + timedelta(hours=15)).isoformat(), "bid": "109", "ask": "111",
            }}

        def payload(entries):
            return json.dumps({"product": "BTC-USD", "sessions": entries}).encode()

        entries = [entry(i, skip=i == 0) for i in range(14)]
        for data in (payload(entries[1:]), payload([*entries[:-1], {
            **entries[-1], "quote": {**entries[-1]["quote"], "observed_at": (START + 14 * DAY).isoformat()},
        }])):
            with self.assertRaisesRegex(ValueError, "record a quote|within its execution session"):
                advance(campaign, snapshot, now=START + 14 * DAY, quotes=data)
            self.assertEqual(status(campaign)["scored_bars"], 0)

        valid = payload(entries)
        report = advance(campaign, snapshot, now=START + 14 * DAY, quotes=valid)
        self.assertEqual(report["state"], "ready_for_review")
        self.assertEqual((report["quoted_sessions"], report["skipped_sessions"]), (13, 1))
        self.assertEqual(report["execution_reference"], "quote_midpoint")
        detail = status(campaign, details=True)
        self.assertEqual(detail["orders"][0]["reference_price"], "110")
        self.assertEqual(Decimal(detail["events"][0]["price"]), Decimal("111.0555"))
        self.assertEqual(detail["events"][0]["happened_at"], entries[1]["quote"]["observed_at"])
        self.assertEqual(Decimal(detail["events"][1]["price"]), Decimal("108.9455"))
        self.assertEqual(report, advance(campaign, snapshot, now=START + 15 * DAY, quotes=valid))
        with self.assertRaisesRegex(ValueError, "revised"):
            advance(campaign, snapshot, now=START + 15 * DAY, quotes=payload([entry(0)]))

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([
                "paper", "publish-review", "--campaign", str(campaign), "--store", str(self.root / "reviews"),
            ]), 0)
        result = json.loads(output.getvalue())
        published = json.loads(Path(result["path"]).read_bytes())
        self.assertEqual(published["last_scored_close"], (START + 14 * DAY).isoformat())
        self.assertEqual(published["last_paper_fill"]["quantity"], detail["events"][-1]["quantity"])
        self.assertIn(published["strategy_target_at_last_close"], {"long", "cash"})
        self.assertNotIn("events", published)
        self.assertNotIn("orders", published)

    def test_external_partials_are_atomic_idempotent_and_reconciled(self):
        campaign = self.register("external", feed="alpaca-iex")
        initial = advance(campaign, self.snapshot(0, feed="alpaca-iex"), now=START)
        self.assertTrue(initial["feed_differs_from_confirmation"])
        self.assertEqual(initial["open_order"]["side"], "buy")
        self.assertEqual(initial["open_order"]["reference_price"], "105")
        buy = initial["open_order"]
        t1, t2 = (START + timedelta(minutes=i) for i in (1, 2))
        first = self.fill(buy, "fill-1", t1, quantity="3", price="101", terminal=False)
        bad = self.fill(buy, "overdraw", t2, quantity="20", price="102", terminal=True)
        with self.assertRaisesRegex(ValueError, "overdraw"):
            import_events(campaign, json.dumps([first, bad]).encode(), now=t2)
        self.assertEqual(status(campaign)["fill_count"], 0)
        partial = import_events(campaign, json.dumps([first, first]).encode(), now=t2)
        self.assertEqual((partial["new_events"], partial["duplicate_events"]), (1, 1))
        self.assertEqual((partial["cash"], partial["units"]), ("696", "3"))
        self.assertEqual(partial["open_order"]["id"], buy["id"])
        second = self.fill(buy, "fill-2", t2, quantity="2", price="102", terminal=True)
        result = import_events(campaign, json.dumps([first, second]).encode(), now=t2)
        self.assertEqual((result["cash"], result["units"]), ("491", "5"))
        self.assertIsNone(result["open_order"])
        self.assertEqual(result["fill_count"], 2)
        self.assertEqual(result["fees_paid"], "2")
        self.assertLess(Decimal(result["observed_shortfall_bps"]), 0)
        self.assertGreater(Decimal(result["modeled_shortfall_bps"]), 0)
        conflict = {**first, "price": "100"}
        with self.assertRaisesRegex(ValueError, "conflicting contents"):
            import_events(campaign, json.dumps([conflict]).encode(), now=t2)

        day14 = START + 14 * DAY
        after_two_weeks = advance(campaign, self.snapshot(14, feed="alpaca-iex"), now=day14)
        sell = after_two_weeks["open_order"]
        self.assertEqual(sell["side"], "sell")
        sold_at = day14 + timedelta(seconds=60)
        sold = self.fill(sell, "fill-3", sold_at, quantity="5", price="100", terminal=True)
        recorded = import_events(campaign, json.dumps([sold]).encode(), now=sold_at)
        self.assertIn("external_reconciliation_required", recorded["review_blockers"])

        bad_check = reconcile(campaign, cash=Decimal(995), units=Decimal(0), observed=sold_at, now=sold_at)
        self.assertEqual(bad_check["reconciliation"]["matches"], 0)
        checked_at = sold_at + timedelta(seconds=1)
        result = reconcile(campaign, cash=Decimal(990), units=Decimal(0), observed=checked_at, now=checked_at)
        self.assertEqual(result["reconciliation"]["matches"], 1)
        self.assertEqual(result["state"], "ready_for_review")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["paper", "status", "--campaign", str(campaign), "--details"]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(len(report["events"]), 3)
        self.assertEqual(len(report["orders"]), 2)

    def test_external_cancel_is_terminal_and_retry_does_not_issue_a_duplicate(self):
        campaign = self.register("external")
        snapshot = self.snapshot(0)
        before = advance(campaign, snapshot, now=START)
        order = before["open_order"]
        event_at = START + timedelta(seconds=1)
        cancel = {
            "id": "cancel-1", "order_id": order["id"], "happened_at": event_at.isoformat(), "kind": "canceled",
        }
        result = import_events(campaign, json.dumps([cancel, cancel]).encode(), now=event_at)
        self.assertIsNone(result["open_order"])
        self.assertEqual(result["fill_count"], 0)
        self.assertIsNone(advance(campaign, snapshot, now=event_at)["open_order"])

    def test_nightly_enrolls_all_passes_advances_and_preserves_old_brief(self):
        bars = self.bars(16)
        (self.root / "paper-bars.csv").write_bytes(write_bars(bars))
        (self.root / "paper-sessions.csv").write_text(
            "open_time,close_time\n" + "".join(
                f"{bar.open_time.isoformat()},{bar.close_time.isoformat()}\n" for bar in bars
            ), encoding="utf-8",
        )
        config = self.root / "nightly.json"
        config.write_text(json.dumps({
            "schema_version": 1, "name": "paper-nightly", "jobs": [], "confirmations": [],
            "paper": [{
                "plan": str(self.plan_path), "start": START.isoformat(), "min_orders": 2,
                "source": {"type": "stocks", "symbol": "SYNTH", "feed": "alpaca-sip",
                           "adjustment": "raw", "bars": "paper-bars.csv", "sessions": "paper-sessions.csv"},
            }],
        }), encoding="utf-8")
        first = START - DAY
        _, registered = run_nightly(config, self.root, first.date(), now=first)
        entry, = registered["paper"]
        self.assertEqual(entry["status"], "enrolled")
        self.assertEqual(len(entry["campaigns"]), 1)
        first_review = START + 14 * DAY
        directory, review = run_nightly(config, self.root, first_review.date(), now=first_review)
        self.assertEqual(review["paper"][0]["reports"][0]["state"], "ready_for_review")
        brief = (directory / "brief.md").read_bytes()
        self.assertIn(b"ready for review", brief)
        later = START + 16 * DAY
        run_nightly(config, self.root, later.date(), now=later)
        self.assertEqual(run_nightly(config, self.root, first_review.date(), now=later)[1], review)
        self.assertEqual((directory / "brief.md").read_bytes(), brief)
