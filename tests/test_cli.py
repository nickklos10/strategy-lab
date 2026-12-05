import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from strategy_lab.cli import read_bars

FIXTURE = Path(__file__).resolve().parents[1] / "examples" / "synthetic_bars.csv"


class CliTest(unittest.TestCase):
    def cli(self, path, fees="1000"):
        return subprocess.run(
            [
                sys.executable, "-m", "strategy_lab", "backtest", str(path),
                "--initial-cash", "1210", "--fee-bps", fees, "--slippage-bps", "1000",
            ],
            capture_output=True,
            text=True,
        )

    def test_example_evaluation_and_reproducibility(self):
        first = self.cli(FIXTURE)
        second = self.cli(FIXTURE)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout)
        report = json.loads(first.stdout)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["bars_sha256"], hashlib.sha256(FIXTURE.read_bytes()).hexdigest())
        self.assertEqual(report["bar_count"], 5)
        for actual, expected in (
            (report["strategy"]["final_equity"], "972"),
            (report["strategy"]["total_fees"], "218"),
            (report["benchmark"]["final_equity"], "1300"),
        ):
            self.assertIsInstance(actual, str)
            self.assertEqual(Decimal(actual), Decimal(expected))
        self.assertEqual(
            report["strategy"]["fills"][0]["execution_time"], "2025-01-08T14:30:00+00:00"
        )

    def test_invalid_file_returns_a_clear_error_without_a_partial_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.csv"
            path.write_text(
                "open_time,close_time,open,close\n2025-01-08T14:30:00,2025-01-08T21:00:00Z,1,1\n",
                encoding="utf-8",
            )
            result = self.cli(path)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        self.assertIn("CSV line 2", result.stderr)
        self.assertIn("must include a timezone", result.stderr)

    def test_invalid_numeric_option_is_a_usage_error(self):
        result = self.cli(FIXTURE, fees="unknown")
        self.assertEqual(result.returncode, 2)
        self.assertIn("expected a decimal number", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_csv_rejects_bad_headers_and_rows(self):
        header = b"open_time,close_time,open,close\n"
        bad_inputs = {
            "duplicate header": b"open_time,close_time,open,close,close\n",
            "extra value": header + b"2025-01-08T14:30:00Z,2025-01-08T21:00:00Z,1,1,1\n",
            "missing value": header + b"2025-01-08T14:30:00Z,2025-01-08T21:00:00Z,1\n",
            "non-finite price": header + b"2025-01-08T14:30:00Z,2025-01-08T21:00:00Z,NaN,1\n",
        }
        for name, raw in bad_inputs.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                read_bars(raw)

    def test_read_bars_normalizes_timezones_to_utc(self):
        bars = read_bars(
            b"open_time,close_time,open,close\n2025-01-08T09:30:00-05:00,2025-01-08T21:00:00Z,1,1\n"
        )
        self.assertEqual(bars[0].open_time.isoformat(), "2025-01-08T14:30:00+00:00")
