"""Persist and execute bounded discovery runs without access to confirmation tools."""

import json
import logging
import sqlite3
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from threading import Lock

from .mcp_catalog import Catalog, object_id
from .reports import discovery_report, report_bytes, summarize_discovery
from .snapshots import put_immutable, sha256
from .strategies import read_search_spec

LOG = logging.getLogger(__name__)
MAX_SPEC_BYTES = 16_384


class Discovery:
    def __init__(self, catalog: Catalog, state: Path) -> None:
        self.catalog = catalog
        self.state = state
        self.state.mkdir(parents=True, exist_ok=True)
        self.execution = json.loads(report_bytes({
            "initial_cash": catalog.initial_cash,
            "costs": asdict(catalog.costs),
        }))
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="strategy-discovery")
        self._guard = Lock()
        self._active: tuple[str, Future] | None = None

    def close(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=False)

    def submit(self, spec: dict) -> dict:
        payload = (json.dumps(spec, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        if len(payload) > MAX_SPEC_BYTES:
            raise ValueError("declarative strategy specification exceeds the size limit")
        parsed = read_search_spec(payload)
        spec_id = sha256(payload)
        put_immutable(self.state / "specs" / f"{spec_id}.json", payload)
        return {"spec_id": spec_id, "settings": sum(len(family.lookbacks) for family in parsed.families)}

    def _spec(self, spec_id: str) -> bytes:
        path = self.state / "specs" / f"{object_id(spec_id)}.json"
        if not path.is_file():
            raise ValueError("unknown strategy specification")
        payload = path.read_bytes()
        if sha256(payload) != spec_id:
            raise ValueError("stored strategy specification failed verification")
        return payload

    def _request(self, run_id: str) -> dict:
        path = self.state / "requests" / f"{object_id(run_id)}.json"
        if not path.is_file():
            raise ValueError("unknown discovery run")
        payload = path.read_bytes()
        if sha256(payload) != run_id:
            raise ValueError("stored discovery request failed verification")
        data = json.loads(payload)
        if data["snapshot_id"] not in self.catalog.datasets or data["execution"] != self.execution:
            raise ValueError("discovery run is outside this approved catalog and execution policy")
        return data

    def _result_path(self, run_id: str, group: str) -> Path:
        return self.state / group / f"{run_id}.json"

    def start(self, snapshot_id: str, spec_id: str) -> dict:
        dataset = self.catalog.datasets.get(object_id(snapshot_id))
        if dataset is None:
            raise ValueError("snapshot is outside the approved discovery catalog")
        spec = self._spec(spec_id)
        self.catalog.limits.check_search(read_search_spec(spec), dataset.bar_count)
        request = {
            "schema_version": 1, "snapshot_id": snapshot_id, "spec_id": spec_id, "execution": self.execution,
        }
        payload = report_bytes(request)
        run_id = sha256(payload)
        with self._guard:
            if not any(self._result_path(run_id, group).exists() for group in ("reports", "errors")):
                if self._active is not None and not self._active[1].done():
                    if self._active[0] != run_id:
                        raise ValueError("a discovery run is active; retry when it finishes")
                else:
                    put_immutable(self._result_path(run_id, "requests"), payload)
                    self._active = (run_id, self._executor.submit(self._execute, run_id, snapshot_id, spec))
        return self.run_status(run_id)

    def _execute(self, run_id: str, snapshot_id: str, spec: bytes) -> None:
        # Across separate stdio client processes sharing a state directory, only one worker holds this lock.
        try:
            with closing(sqlite3.connect(self.state / "worker.sqlite3", timeout=0)) as connection:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        return
                    raise
                if any(self._result_path(run_id, group).exists() for group in ("reports", "errors")):
                    return
                report = discovery_report(
                    self.catalog.datasets[snapshot_id].snapshot.raw_bars,
                    spec,
                    initial_cash=self.catalog.initial_cash,
                    costs=self.catalog.costs,
                    snapshot_id=snapshot_id,
                )
                put_immutable(self._result_path(run_id, "reports"), report_bytes(report))
        except Exception:
            LOG.exception("Discovery run %s failed", run_id)
            put_immutable(self._result_path(run_id, "errors"), report_bytes({
                "error": "Discovery failed. The server log contains the run details.",
            }))

    def _report(self, run_id: str, request: dict) -> tuple[dict, str]:
        path = self._result_path(run_id, "reports")
        if not path.is_file():
            raise ValueError("discovery report is not complete")
        payload = path.read_bytes()
        report = json.loads(payload)
        snapshot = self.catalog.datasets[request["snapshot_id"]].snapshot
        if (report.get("snapshot_id") != request["snapshot_id"]
                or report.get("spec_sha256") != request["spec_id"]
                or report.get("bars_sha256") != sha256(snapshot.raw_bars)):
            raise ValueError("stored report does not match the approved discovery inputs")
        return report, sha256(payload)

    def run_status(self, run_id: str) -> dict:
        request = self._request(run_id)
        result = {"run_id": run_id, "snapshot_id": request["snapshot_id"], "spec_id": request["spec_id"]}
        if self._result_path(run_id, "reports").is_file():
            report, digest = self._report(run_id, request)
            return {**result, "status": "complete", "report_sha256": digest, **summarize_discovery(report)}
        error = self._result_path(run_id, "errors")
        if error.is_file():
            return {**result, "status": "failed", **json.loads(error.read_bytes())}
        with self._guard:
            running = self._active is not None and self._active[0] == run_id and not self._active[1].done()
        return {**result, "status": "running" if running else "pending"}

    def trials(self, run_id: str, fold: int, offset: int, limit: int) -> dict:
        if fold < 0 or offset < 0 or not 1 <= limit <= 50:
            raise ValueError("use a nonnegative fold and offset and a limit from 1 to 50")
        request = self._request(run_id)
        report, digest = self._report(run_id, request)
        if fold >= len(report["folds"]):
            raise ValueError("fold index is outside this discovery run")
        scored = report["folds"][fold]
        total = len(scored["trials"])
        stop = min(offset + limit, total)
        return {
            "run_id": run_id, "report_sha256": digest, "fold": fold, "trial_count": total,
            "train": scored["train"], "validation": scored["validation"], "test": scored["test"],
            "selected": scored["selected"], "test_excess_return": scored["test_excess_return"],
            "trials": scored["trials"][offset:stop], "next_offset": stop if stop < total else None,
        }
