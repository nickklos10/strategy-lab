import asyncio
import contextlib
import hashlib
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from strategy_lab.bar_csv import read_bars
from strategy_lab.cli import main
from strategy_lab.mcp_catalog import read_catalog
from strategy_lab.mcp_discovery import Discovery
from strategy_lab.snapshots import save_snapshot

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
TOKEN = "synthetic-loopback-token-" + "t" * 34
CLIENT_TIMEOUT = timedelta(seconds=10)


class MCPFixture:
    def prepare(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.catalog_path = self.root / "catalog.json"
        self.state = self.root / "state"
        bars = read_bars((EXAMPLES / "synthetic_research_bars.csv").read_bytes())
        market = {
            "asset_class": "crypto", "venue": "binance_spot", "symbol": "SYNTH",
            "interval": "1d", "adjustment": "raw", "feed": "fixtures",
        }
        self.approved = save_snapshot(self.root, bars, market=market, coverage={}, sources=[])
        holdout = tuple(replace(
            bar, open_time=bar.open_time + timedelta(days=45), close_time=bar.close_time + timedelta(days=45),
        ) for bar in bars)
        self.unlisted = save_snapshot(self.root, holdout, market=market, coverage={}, sources=[])
        self.spec = json.loads((EXAMPLES / "strategy_search.json").read_bytes())
        self.data = {
            "schema_version": 1,
            "datasets": [{
                "name": "development",
                "snapshot_id": self.approved.snapshot_id,
                "approved_through": bars[-1].close_time.isoformat(),
            }],
            "execution": {"initial_cash": "10000", "costs": {"fee_bps": "10", "slippage_bps": "5"}},
            "limits": {"max_bars": 100, "max_trials": 100, "max_signal_operations": 10000},
        }
        self.catalog_path.write_text(json.dumps(self.data), encoding="utf-8")


class CatalogAndWorkerTest(MCPFixture, unittest.TestCase):
    def setUp(self):
        self.prepare()

    def test_catalog_rejects_a_snapshot_with_bars_after_the_approval_cutoff(self):
        self.data["datasets"][0]["snapshot_id"] = self.unlisted.snapshot_id
        self.catalog_path.write_text(json.dumps(self.data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "approved time boundary"):
            read_catalog(self.catalog_path)

    def test_initializer_approves_one_snapshot_without_overwriting_catalog(self):
        self.catalog_path.unlink()
        args = ["mcp-init", "--snapshot", str(self.approved.manifest), "--fee-bps", "60", "--slippage-bps", "5"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(args), 0)
        catalog = read_catalog(self.catalog_path)
        self.assertEqual(list(catalog.datasets), [self.approved.snapshot_id])
        dataset = catalog.datasets[self.approved.snapshot_id]
        self.assertEqual(dataset.approved_through, dataset.last_close)
        original = self.catalog_path.read_bytes()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(args), 0)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main([*args[:-1], "10"]), 2)
        self.assertEqual(self.catalog_path.read_bytes(), original)

    def test_budget_refusal_leaves_no_run(self):
        self.data["limits"]["max_trials"] = 27
        self.catalog_path.write_text(json.dumps(self.data), encoding="utf-8")
        service = Discovery(read_catalog(self.catalog_path), self.state)
        self.addCleanup(service.close)
        spec_id = service.submit(self.spec)["spec_id"]
        with self.assertRaisesRegex(ValueError, "budget"):
            service.start(self.approved.snapshot_id, spec_id)
        self.assertFalse((self.state / "requests").exists())

    def test_interrupted_request_resumes_and_revoked_catalog_cannot_read_old_report(self):
        catalog = read_catalog(self.catalog_path)
        first = Discovery(catalog, self.state)
        spec_id = first.submit(self.spec)["spec_id"]
        # Simulate another process occupying the worker until this attempt exits.
        with contextlib.closing(sqlite3.connect(self.state / "worker.sqlite3")) as claim:
            claim.execute("BEGIN IMMEDIATE")
            run_id = first.start(self.approved.snapshot_id, spec_id)["run_id"]
            first.close()
            self.assertEqual(first.run_status(run_id)["status"], "pending")
        second = Discovery(catalog, self.state)
        self.assertEqual(second.start(self.approved.snapshot_id, spec_id)["run_id"], run_id)
        second.close()
        self.assertEqual(second.run_status(run_id)["status"], "complete")
        revoked = Discovery(replace(catalog, datasets={}), self.state)
        self.addCleanup(revoked.close)
        with self.assertRaisesRegex(ValueError, "outside"):
            revoked.run_status(run_id)

    def test_http_requires_a_token_before_serving(self):
        env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
        env.pop("STRATEGY_LAB_MCP_TOKEN", None)
        response = subprocess.run(
            [sys.executable, "-m", "strategy_lab", "mcp", "--catalog", str(self.catalog_path),
             "--state", str(self.state), "--transport", "streamable-http"],
            capture_output=True, text=True, timeout=10, env=env,
        )
        self.assertEqual(response.returncode, 2)
        self.assertIn("STRATEGY_LAB_MCP_TOKEN", response.stderr)
        self.assertEqual(response.stdout, "")


class MCPTransportTest(MCPFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.prepare()
        reviews = self.root / "reviews"
        reviews.mkdir()
        report = json.dumps({
            "schema_version": 1, "kind": "paper_review", "campaign_id": "sample",
            "market": {"symbol": "BTC-USD"}, "candidate": {"rule": "momentum", "lookback": 1},
            "state": "observing", "last_scored_close": "2025-01-01T00:00:00+00:00",
        }).encode()
        self.review_id = hashlib.sha256(report).hexdigest()
        (reviews / f"{self.review_id}.json").write_bytes(report)
        self.args = ["-m", "strategy_lab", "mcp", "--catalog", str(self.catalog_path), "--paper-reviews", str(reviews)]

    async def call(self, session, name, **args):
        result = await session.call_tool(name, args)
        self.assertFalse(result.isError, result.content)
        self.assertIsNotNone(result.structuredContent)
        return result.structuredContent

    async def try_workflow(self, session):
        tools = await session.list_tools()
        self.assertEqual({tool.name for tool in tools.tools}, {
            "list_discovery_datasets", "submit_strategy_spec", "start_discovery_run",
            "get_discovery_run", "get_trial_page", "list_paper_reviews", "get_paper_review",
        })
        self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools.tools if tool.name.endswith("paper_review")
                            or tool.name.endswith("paper_reviews")))
        reviews = await self.call(session, "list_paper_reviews")
        self.assertEqual([item["review_id"] for item in reviews["reviews"]], [self.review_id])
        self.assertIsNone(reviews["next_offset"])
        review = await self.call(session, "get_paper_review", review_id=self.review_id)
        self.assertEqual(review["state"], "observing")
        for ref in ("../confirmation_results/secret", "f" * 64):
            result = await session.call_tool("get_paper_review", {"review_id": ref})
            self.assertTrue(result.isError)
        catalog = await self.call(session, "list_discovery_datasets")
        self.assertEqual(
            [row["snapshot_id"] for row in catalog["datasets"]], [self.approved.snapshot_id]
        )
        proposal = await self.call(session, "submit_strategy_spec", spec=self.spec)
        bad = await session.call_tool("submit_strategy_spec", {"spec": {**self.spec, "code": "return 1"}})
        self.assertTrue(bad.isError)
        hidden = await session.call_tool("start_discovery_run", {
            "snapshot_id": self.unlisted.snapshot_id, "spec_id": proposal["spec_id"],
        })
        self.assertTrue(hidden.isError)
        traversal = await session.call_tool("get_discovery_run", {"run_id": "../confirmation_results/test"})
        self.assertTrue(traversal.isError)
        run = await self.call(
            session, "start_discovery_run", snapshot_id=self.approved.snapshot_id, spec_id=proposal["spec_id"],
        )
        for _ in range(100):
            result = await self.call(session, "get_discovery_run", run_id=run["run_id"])
            if result["status"] == "complete":
                break
            self.assertNotEqual(result["status"], "failed", result)
            await asyncio.sleep(0.02)
        self.assertEqual(result["status"], "complete")
        echoed = await self.call(
            session, "start_discovery_run", snapshot_id=self.approved.snapshot_id, spec_id=proposal["spec_id"],
        )
        self.assertEqual(echoed, result)
        page = await self.call(session, "get_trial_page", run_id=run["run_id"], fold=0, limit=2)
        next_page = await self.call(
            session, "get_trial_page", run_id=run["run_id"], fold=0, offset=page["next_offset"],
        )
        return result, page, next_page

    async def test_stdio_and_http_match_cli_and_reject_unapproved_data(self):
        params = StdioServerParameters(
            command=sys.executable, args=self.args + ["--state", str(self.state)],
            cwd=ROOT, env={"PYTHONPATH": str(ROOT / "src")},
        )
        with tempfile.TemporaryFile(mode="w+") as logs:
            async with stdio_client(params, errlog=logs) as (reader, writer):
                async with ClientSession(
                    reader, writer, read_timeout_seconds=CLIENT_TIMEOUT,
                    client_info=types.Implementation(name="stdio-evaluation", version="1"),
                ) as session:
                    await session.initialize()
                    stdio = await self.try_workflow(session)

        with socket.socket() as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
        url = f"http://127.0.0.1:{port}/mcp"
        http_state = self.root / "remote-state"
        with tempfile.TemporaryFile() as logs:
            server = await asyncio.create_subprocess_exec(
                sys.executable, *self.args, "--state", str(http_state),
                "--transport", "streamable-http", "--port", str(port),
                cwd=ROOT, stdout=logs, stderr=logs,
                env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "STRATEGY_LAB_MCP_TOKEN": TOKEN},
            )
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=1.0) as anonymous:
                    for _ in range(100):
                        try:
                            denied = await anonymous.get(url)
                            break
                        except httpx.ConnectError:
                            if server.returncode is not None:
                                self.fail("MCP HTTP server exited before listening")
                            await asyncio.sleep(0.05)
                    else:
                        self.fail("MCP HTTP server did not start listening")
                    self.assertEqual(denied.status_code, 401)
                    wrong = await anonymous.get(url, headers={"Authorization": "Bearer wrong-token"})
                    self.assertEqual(wrong.status_code, 401)
                    origin = await anonymous.get(url, headers={
                        "Authorization": f"Bearer {TOKEN}", "Origin": "https://not-approved.example",
                    })
                    self.assertEqual(origin.status_code, 403)

                async with httpx.AsyncClient(
                    trust_env=False, headers={"Authorization": f"Bearer {TOKEN}"},
                ) as authorized:
                    async with streamable_http_client(url, http_client=authorized) as (reader, writer, _):
                        async with ClientSession(
                            reader, writer, read_timeout_seconds=CLIENT_TIMEOUT,
                            client_info=types.Implementation(name="http-evaluation", version="1"),
                        ) as session:
                            await session.initialize()
                            http = await self.try_workflow(session)
            finally:
                if server.returncode is None:
                    server.terminate()
                    try:
                        await asyncio.wait_for(server.wait(), timeout=8)
                    except asyncio.TimeoutError:
                        server.kill()
                        await server.wait()
        self.assertEqual(stdio, http)

        status, first, rest = stdio
        self.assertTrue((http_state / "reports" / f"{status['run_id']}.json").exists())
        spec_path = self.state / "specs" / f"{status['spec_id']}.json"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main([
                "walk-forward", "--snapshot", str(self.approved.manifest), "--spec", str(spec_path),
                "--fee-bps", "10", "--slippage-bps", "5",
            ]), 0)
        self.assertEqual(status["report_sha256"], hashlib.sha256(output.getvalue().encode()).hexdigest())
        expected = json.loads(output.getvalue())["folds"][0]
        self.assertEqual(first["trials"] + rest["trials"], expected["trials"])
        self.assertEqual(first["selected"], expected["selected"])
        self.assertIsNone(rest["next_offset"])
