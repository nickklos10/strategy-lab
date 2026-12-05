import csv
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from calendar import timegm
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from zipfile import ZipFile

from strategy_lab.bar_csv import read_bars
from strategy_lab.binance import ARCHIVE_URL, ingest_binance
from strategy_lab.stocks import import_stock_csv

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
UTC = timezone.utc


def kline(day, *, microseconds=False, price="100.25"):
    unit = 1_000_000 if microseconds else 1_000
    start = timegm(day.timetuple()) * unit
    close = start + 86_400 * unit - 1
    return [start, "100", "101", "99", price, "5", close, "500", 10, "1", "100", "0"]


def zip_bars(label, rows):
    buffer = io.BytesIO()
    text = io.StringIO(newline="")
    csv.writer(text, lineterminator="\n").writerows(rows)
    with ZipFile(buffer, "w") as archive:
        archive.writestr(f"BTCUSDT-1d-{label}.csv", text.getvalue())
    return buffer.getvalue()


def archive_responses(label, rows, *, frequency="daily"):
    data = zip_bars(label, rows)
    name = f"BTCUSDT-1d-{label}.zip"
    location = f"{ARCHIVE_URL}/{frequency}/klines/BTCUSDT/1d/{name}"
    return {
        location: data,
        f"{location}.CHECKSUM": f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode(),
    }


class MarketDataTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = self.root / "data"

    def test_archive_normalizes_timestamp_transition_and_preserves_raw_data(self):
        start = date(2024, 12, 31)
        transition = date(2025, 1, 1)
        responses = {
            **archive_responses(start.isoformat(), [kline(start)]),
            **archive_responses(transition.isoformat(), [kline(transition, microseconds=True)]),
        }

        def ingest(payloads):
            return ingest_binance(
                "BTCUSDT", start, date(2025, 1, 2), self.store, source="archive",
                as_of=datetime(2025, 1, 5, tzinfo=UTC), fetch=payloads.__getitem__,
            )

        first = ingest(responses)
        replay = ingest(responses)
        self.assertEqual(replay, first)
        manifest = json.loads(first.manifest.read_bytes())
        normalized = first.bars.read_bytes()
        self.assertEqual(first.snapshot_id, hashlib.sha256(first.manifest.read_bytes()).hexdigest())
        self.assertEqual(manifest["bars"]["rows"], 2)
        self.assertEqual(manifest["market"]["venue"], "binance_spot")
        for raw in manifest["sources"]:
            contents = (self.store / raw["object"]).read_bytes()
            self.assertEqual(contents, responses[raw["locator"]])
            self.assertEqual(hashlib.sha256(contents).hexdigest(), raw["sha256"])
        self.assertEqual(hashlib.sha256(normalized).hexdigest(), manifest["bars"]["sha256"])

        bars = read_bars(normalized)
        self.assertEqual(bars[0].close_time, bars[1].open_time)
        self.assertEqual(bars[1].open_time.isoformat(), "2025-01-01T00:00:00+00:00")
        self.assertEqual(bars[1].close_time.isoformat(), "2025-01-02T00:00:00+00:00")

        revised = ingest({
            **responses,
            **archive_responses(transition.isoformat(), [kline(transition, microseconds=True, price="101")]),
        })
        self.assertNotEqual(revised.snapshot_id, first.snapshot_id)
        self.assertNotEqual(revised.bars, first.bars)
        self.assertEqual(first.bars.read_bytes(), normalized)
        self.assertEqual(json.loads(first.manifest.read_bytes()), manifest)

    def test_checksum_failure_cannot_publish_a_snapshot(self):
        day = date(2025, 1, 1)
        responses = archive_responses(day.isoformat(), [kline(day, microseconds=True)])
        checksum = next(url for url in responses if url.endswith(".CHECKSUM"))
        responses[checksum] = responses[checksum].replace(b"\n", b".bad\n")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            ingest_binance(
                "BTCUSDT", day, date(2025, 1, 2), self.store, source="archive",
                as_of=datetime(2025, 1, 3, tzinfo=UTC), fetch=responses.__getitem__,
            )
        self.assertFalse(self.store.exists())

    def test_archive_uses_a_monthly_file_for_a_complete_mature_month(self):
        start = date(2025, 1, 1)
        february = date(2025, 2, 1)
        month = [kline(start + timedelta(days=i), microseconds=True) for i in range(31)]
        responses = {
            **archive_responses("2025-01", month, frequency="monthly"),
            **archive_responses("2025-02-01", [kline(february, microseconds=True)]),
        }
        result = ingest_binance(
            "BTCUSDT", start, date(2025, 2, 2), self.store, source="archive",
            as_of=datetime(2025, 2, 10, tzinfo=UTC), fetch=responses.__getitem__,
        )
        self.assertEqual(result.bar_count, 32)

    def test_rest_pages_have_disjoint_ranges_and_exclude_forming_bars(self):
        queries = []

        def fetch(url):
            query = parse_qs(urlparse(url).query)
            queries.append(query)
            day = datetime.fromtimestamp(int(query["startTime"][0]) // 1000, UTC).date()
            rows = [kline(day)]
            if day.day == 2:
                rows.append(kline(date(2025, 1, 3)))  # Still forming at the cutoff.
            return json.dumps(rows).encode()

        with patch("strategy_lab.binance.REST_PAGE_DAYS", 1):
            result = ingest_binance(
                "BTCUSDT", date(2025, 1, 1), date(2025, 1, 4), self.store,
                source="rest", as_of=datetime(2025, 1, 3, 15, tzinfo=UTC), fetch=fetch,
            )
        self.assertEqual(len(queries), 2)
        self.assertEqual(int(queries[0]["endTime"][0]) + 1, int(queries[1]["startTime"][0]))
        self.assertEqual(int(queries[1]["endTime"][0]) + 1, timegm(date(2025, 1, 3).timetuple()) * 1000)
        self.assertEqual(result.bar_count, 2)
        coverage = json.loads(result.manifest.read_bytes())["coverage"]
        self.assertEqual(coverage["requested_end_exclusive"], "2025-01-04")
        self.assertEqual(coverage["effective_end_exclusive"], "2025-01-03")

    def test_missing_duplicate_and_unexpected_completed_bars_fail_closed(self):
        day = date(2025, 1, 1)
        for rows, expected in (
            ([], "missing 1 expected"),
            ([kline(day), kline(day)], "duplicate bar"),
            ([kline(day), kline(date(2025, 1, 2))], "unexpected bar"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                ingest_binance(
                    "BTCUSDT", day, date(2025, 1, 2), self.store, source="rest",
                    as_of=datetime(2025, 1, 4, tzinfo=UTC),
                    fetch=lambda _url: json.dumps(rows).encode(),
                )
        self.assertFalse(self.store.exists())

    def test_stock_schedule_handles_early_close_gap_and_unclosed_session(self):
        bars = self.root / "stock.csv"
        bars.write_text(
            "open_time,close_time,open,close\n"
            "2025-11-26T09:30:00-05:00,2025-11-26T16:00:00-05:00,100,101\n"
            "2025-11-28T09:30:00-05:00,2025-11-28T13:00:00-05:00,102,103\n"
            "2025-12-01T09:30:00-05:00,2025-12-01T16:00:00-05:00,103,105\n",
            encoding="utf-8",
        )
        sessions = self.root / "sessions.csv"
        sessions.write_text(
            "open_time,close_time\n"
            "2025-11-26T09:30:00-05:00,2025-11-26T16:00:00-05:00\n"
            "2025-11-28T09:30:00-05:00,2025-11-28T13:00:00-05:00\n"
            "2025-12-01T09:30:00-05:00,2025-12-01T16:00:00-05:00\n",
            encoding="utf-8",
        )
        result = import_stock_csv(
            bars, sessions, self.store, symbol="SAMPLE", feed="test-feed", adjustment="split",
            as_of=datetime(2025, 12, 1, 18, tzinfo=UTC),
        )
        normalized = read_bars(result.bars.read_bytes())
        manifest = json.loads(result.manifest.read_bytes())
        self.assertEqual(result.bar_count, 2)
        self.assertEqual(normalized[-1].close_time.isoformat(), "2025-11-28T18:00:00+00:00")
        self.assertEqual(manifest["coverage"]["excluded_unclosed_sessions"], 1)
        self.assertEqual(manifest["market"]["adjustment"], "split")
        self.assertEqual(manifest["market"]["feed"], "test-feed")

        bars.write_text("\n".join(bars.read_text(encoding="utf-8").splitlines()[:2]) + "\n")
        with self.assertRaisesRegex(ValueError, "missing 1 expected"):
            import_stock_csv(
                bars, sessions, self.store, symbol="SAMPLE", feed="test-feed", adjustment="split",
                as_of=datetime(2025, 12, 1, 18, tzinfo=UTC),
            )
        self.assertEqual(list(result.manifest.parent.iterdir()), [result.manifest])

    def test_stock_cli_snapshot_works_through_backtest_entry_point(self):
        command = [sys.executable, "-m", "strategy_lab"]
        ingest = subprocess.run(
            command + [
                "ingest", "stocks", str(EXAMPLES / "synthetic_bars.csv"),
                "--sessions", str(EXAMPLES / "synthetic_sessions.csv"), "--symbol", "SYNTH",
                "--feed", "fixtures", "--adjustment", "raw", "--store", str(self.store),
                "--as-of", "2025-01-11T00:00:00Z",
            ],
            capture_output=True, text=True,
        )
        self.assertEqual(ingest.returncode, 0, ingest.stderr)
        dataset = json.loads(ingest.stdout)
        backtest = command + [
            "backtest", "--snapshot", dataset["manifest"], "--initial-cash", "1210",
            "--fee-bps", "1000", "--slippage-bps", "1000",
        ]
        run = subprocess.run(backtest, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        manifest = json.loads(Path(dataset["manifest"]).read_bytes())
        report = json.loads(run.stdout)
        self.assertEqual(report["bars_sha256"], manifest["bars"]["sha256"])
        self.assertEqual(report["snapshot_id"], dataset["snapshot_id"])
        self.assertEqual(report["bar_count"], 5)
        self.assertEqual(report["strategy"]["final_equity"], "972.0")

        with Path(dataset["bars"]).open("ab") as changed:
            changed.write(b"\n")
        tampered = subprocess.run(backtest, capture_output=True, text=True)
        self.assertEqual(tampered.returncode, 2)
        self.assertIn("fail SHA-256 verification", tampered.stderr)
        self.assertEqual(tampered.stdout, "")
