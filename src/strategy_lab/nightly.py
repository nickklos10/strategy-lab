"""Run a dated research slot with immutable per-stage checkpoints."""

import base64
import csv
import json
import re
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, time, timezone
from decimal import DecimalException
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import BadZipFile

from .bar_csv import utc_timestamp
from .confirmation_cli import confirm_report
from .confirmation_plan import Plan, read_plan
from .nightly_config import Job, NightlyConfig, read_config
from .paper import advance as advance_paper
from .paper import enroll as enroll_paper
from .reports import discovery_report, report_bytes
from .snapshots import put_immutable, sha256, verify_snapshot
from .strategies import with_fields

STAGE_ERRORS = (OSError, ValueError, OverflowError, DecimalException, csv.Error, BadZipFile)
PAPER_ERRORS = (*STAGE_ERRORS, sqlite3.Error)


@contextmanager
def slot_lock(directory: Path):
    try:
        import fcntl
    except ImportError as exc:
        raise ValueError("nightly runs require a filesystem with POSIX file locking") from exc

    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("this nightly slot is already running") from exc
        yield


def publish(path: Path, payload: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        pending = Path(staged.name)
        try:
            staged.write(payload)
            staged.close()
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def frozen_specs(directory: Path, root: Path, config: NightlyConfig, config_sha: str) -> dict[str, bytes]:
    path = directory / "inputs.json"
    if path.exists():
        inputs = with_fields(json.loads(path.read_bytes()), {"config_sha256", "specs"}, "nightly inputs")
        if inputs["config_sha256"] != config_sha:
            raise ValueError("nightly config changed for this slot; retry with the original config")
        stored = with_fields(inputs["specs"], {job.name for job in config.jobs}, "stored strategy specs")
        if any(not isinstance(value, str) for value in stored.values()):
            raise ValueError("invalid stored strategy spec encoding")
        return {
            job.name: base64.b64decode(stored[job.name], validate=True)
            for job in config.jobs
        }
    specs = {job.name: (root / job.spec).read_bytes() for job in config.jobs}
    put_immutable(path, report_bytes({
        "config_sha256": config_sha,
        "specs": {name: base64.b64encode(raw).decode("ascii") for name, raw in specs.items()},
    }))
    return specs


def checked_digest(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("invalid nightly checkpoint digest")
    return value


def summarize_discovery(report: dict) -> dict:
    selection = set()
    rejected = Counter()
    trials = 0
    for fold in report["folds"]:
        if fold["selected"] is not None:
            choice = fold["selected"]
            selection.add((choice["rule"], choice["lookback"]))
        for trial in fold["trials"]:
            trials += 1
            if trial["rejection"]:
                rejected[trial["rejection"]] += 1
    return {
        "bar_count": report["bar_count"],
        "spec_sha256": report["spec_sha256"],
        "folds": len(report["folds"]),
        "trials": trials,
        "cash_folds": sum(fold["selected"] is None for fold in report["folds"]),
        "rejections": dict(sorted(rejected.items())),
        "selected": [{"rule": rule, "lookback": lookback} for rule, lookback in sorted(selection)],
    }


def run_discovery(
    job: Job, spec: bytes, *, root: Path, store: Path, directory: Path, cutoff: datetime,
    protect_from: datetime | None,
) -> dict:
    result = {"name": job.name, "market": job.source.market(), "requested_cutoff": cutoff.isoformat()}
    job_dir = directory / "jobs" / job.name
    snapshot_ref = job_dir / "snapshot.json"
    try:
        if not snapshot_ref.exists():
            snapshot = job.source.acquire(root, store, cutoff, protect_from)
            put_immutable(snapshot_ref, report_bytes({
                "snapshot_id": snapshot.snapshot_id, "cutoff": cutoff.isoformat(),
            }))
        receipt = with_fields(json.loads(snapshot_ref.read_bytes()), {"snapshot_id", "cutoff"}, "snapshot receipt")
        snapshot_id = checked_digest(receipt["snapshot_id"])
        if not isinstance(receipt["cutoff"], str) or utc_timestamp(receipt["cutoff"]) > cutoff:
            raise ValueError("stored snapshot cutoff exceeds the active discovery boundary")
        snapshot = verify_snapshot(store / "snapshots" / f"{snapshot_id}.json")
        result.update(snapshot_id=snapshot_id, used_cutoff=receipt["cutoff"])
    except STAGE_ERRORS as exc:
        return {**result, "status": "data_error", "error": str(exc)}

    report_ref = job_dir / "discovery.sha256"
    try:
        if not report_ref.exists():
            payload = report_bytes(discovery_report(
                snapshot.raw_bars, spec, initial_cash=job.initial_cash,
                costs=job.costs, snapshot_id=snapshot_id,
            ))
            digest = sha256(payload)
            put_immutable(job_dir / f"{digest}.json", payload)
            put_immutable(report_ref, digest.encode("ascii"))
        digest = checked_digest(report_ref.read_text(encoding="ascii"))
        report_path = job_dir / f"{digest}.json"
        raw = report_path.read_bytes()
        if sha256(raw) != digest:
            raise ValueError("stored discovery report fails SHA-256 verification")
        report = json.loads(raw)
        if report["snapshot_id"] != snapshot_id or report["spec_sha256"] != sha256(spec):
            raise ValueError("stored discovery report does not match the frozen inputs")
        return {
            **result, "status": "complete", "report": str(report_path.relative_to(directory)),
            "report_sha256": digest, **summarize_discovery(report),
        }
    except STAGE_ERRORS as exc:
        return {**result, "status": "search_error", "error": str(exc)}


def process_confirmations(
    paths: tuple[tuple[Path, Path, Plan], ...], cutoff: datetime
) -> tuple[list[dict], list[Plan]]:
    results = []
    withheld = []
    for plan_path, snapshot_path, plan in paths:
        entry = {
            "plan_id": plan_path.stem, "market": plan.market, "start": plan.start.isoformat(),
            "end": plan.end.isoformat(),
        }
        if cutoff < plan.end:
            results.append({**entry, "status": "pending"})
            withheld.append(plan)
            continue
        try:
            report = confirm_report(plan_path, snapshot_path, cutoff)
        except STAGE_ERRORS as exc:
            results.append({**entry, "status": "confirmation_error", "error": str(exc)})
            withheld.append(plan)
            continue
        results.append({**entry, "status": "complete", "report": report})
    return results, withheld


def process_paper(config: NightlyConfig, root: Path, store: Path, directory: Path,
                  cutoff: datetime, now: datetime) -> list[dict]:
    results = []
    for index, job in enumerate(config.paper):
        checkpoint = directory / "paper" / f"{index}.json"
        if checkpoint.exists():
            results.append(json.loads(checkpoint.read_bytes()))
            continue
        path = root / job.plan
        entry = {"plan_id": path.stem, "symbol": job.source.symbol, "start": job.start.isoformat()}
        try:
            plan = read_plan(path)
            source_market = job.source.market()
            if ({key: value for key, value in source_market.items() if key != "feed"}
                    != {key: value for key, value in plan.market.items() if key != "feed"}):
                raise ValueError("paper source does not match the confirmation market")
            receipt = path.parent.parent / "confirmation_results" / path.name
            if cutoff < plan.end or not receipt.exists():
                results.append({**entry, "status": "pending_confirmation"})
                continue
            campaigns = enroll_paper(
                path, store / "paper", candidate=None, mode="shadow", start=job.start,
                now=now, feed=job.source.feed, min_orders=job.min_orders,
            )
            paths = [str(campaign.relative_to(store)) for campaign in campaigns]
            if not campaigns:
                result = {**entry, "status": "no_passes"}
            elif cutoff <= job.start:
                result = {**entry, "status": "enrolled", "campaigns": paths}
            else:
                snapshot = job.source.acquire(root, store, cutoff, None)
                states = [advance_paper(campaign, snapshot.manifest, now=cutoff) for campaign in campaigns]
                result = {**entry, "status": "advanced", "campaigns": paths, "reports": states}
        except PAPER_ERRORS as exc:
            results.append({**entry, "status": "paper_error", "error": str(exc)})
            continue
        put_immutable(checkpoint, report_bytes(result))
        results.append(result)
    return results


def run_nightly(config_path: Path, store: Path, day: date, *, now: datetime) -> tuple[Path, dict]:
    cutoff = datetime.combine(day, time.min, timezone.utc)
    if now.utcoffset() is None or cutoff > now:
        raise ValueError("nightly slot must have reached its UTC cutoff")

    config_raw = config_path.read_bytes()
    config_sha = sha256(config_raw)
    config = read_config(config_raw)
    root = config_path.parent
    directory = store / "runs" / config.name / day.isoformat()
    with slot_lock(directory):
        specs = frozen_specs(directory, root, config, config_sha)
        paths = tuple(
            (root / entry.plan, root / entry.snapshot, read_plan(root / entry.plan))
            for entry in config.confirmations
        )
        if len({path.stem for path, _, _ in paths}) != len(paths):
            raise ValueError("nightly confirmation plans must be distinct")
        confirmations, withheld = process_confirmations(paths, cutoff)
        paper = process_paper(config, root, store, directory, cutoff, now)
        discovery = []
        for job in config.jobs:
            market = job.source.market()
            protected_starts = (
                plan.start for plan in withheld
                if all(plan.market.get(key) == market.get(key) for key in ("asset_class", "venue", "symbol", "interval"))
            )
            protect_from = min(protected_starts, default=None)
            as_of = min(cutoff, protect_from) if protect_from is not None else cutoff
            discovery.append(run_discovery(
                job, specs[job.name], root=root, store=store, directory=directory,
                cutoff=as_of, protect_from=protect_from,
            ))

        failed = any(item["status"].endswith("_error") for item in discovery + confirmations + paper)
        manifest = {
            "schema_version": 1, "run_id": f"{config.name}/{day.isoformat()}", "cutoff": cutoff.isoformat(),
            "config_sha256": config_sha, "discovery": discovery, "confirmations": confirmations,
            "status": "failed" if failed else "complete",
        }
        if config.paper:
            manifest["paper"] = paper
        publish(directory / "brief.md", render_brief(manifest).encode("utf-8"))
        publish(directory / "manifest.json", report_bytes(manifest))
        return directory, manifest


def candidate_name(candidate: dict) -> str:
    return f"{candidate['rule']} ({candidate['lookback']})"


def one_line(value: str) -> str:
    return " ".join(value.split()).replace("<", "&lt;").replace(">", "&gt;")


def render_brief(manifest: dict) -> str:
    lines = [f"# Morning brief · {manifest['run_id']}", "", f"UTC cutoff {manifest['cutoff']}", "", "## Discovery", ""]
    if not manifest["discovery"]:
        lines.append("No discovery jobs configured.")
    for job in manifest["discovery"]:
        lines.append(f"### {job['name']} · {one_line(job['market']['symbol'])}")
        lines.append("")
        if job["status"] != "complete":
            stage = "Data" if job["status"] == "data_error" else "Search"
            lines.extend((f"**{stage} failure.** {one_line(job['error'])}", ""))
            continue
        lines.append(
            f"{job['bar_count']} bars with data cutoff {job['used_cutoff']}. "
            f"{job['trials']} trials across {job['folds']} folds. {job['cash_folds']} folds stayed in cash."
        )
        choices = ", ".join(candidate_name(candidate) for candidate in job["selected"])
        lines.append(f"Selected for review · {choices}" if choices else "No discovery candidates survived.")
        if job["rejections"]:
            summary = ", ".join(f"{reason.replace('_', ' ')} ({count})" for reason, count in job["rejections"].items())
            lines.append(f"Rejections · {summary}.")
        lines.extend((f"Snapshot `{job['snapshot_id']}` · [Trial report]({job['report']})", ""))

    lines.extend(("## Confirmation", ""))
    if not manifest["confirmations"]:
        lines.extend(("No confirmation plans configured.", ""))
    completed = 0
    passed = 0
    for entry in manifest["confirmations"]:
        lines.extend((f"### {one_line(entry['market']['symbol'])} · `{entry['plan_id'][:12]}`", ""))
        if entry["status"] == "pending":
            lines.extend((f"Pending through {entry['end']}.", ""))
        elif entry["status"] == "confirmation_error":
            lines.extend((f"**Confirmation failure.** {one_line(entry['error'])}", ""))
        else:
            completed += 1
            for item in entry["report"]["candidates"]:
                passed += item["status"] == "passed"
                primary = item["by_block_length"][0]
                p = primary["adjusted_p"]
                adjusted = f"{p:.4g}" if p is not None else "unavailable"
                lines.append(
                    f"- {candidate_name(item['candidate'])} · {item['status'].replace('_', ' ')} · "
                    f"{primary['mean_excess'] * 10000:.2f} bps/session · adjusted p {adjusted} · "
                    f"{item['fill_count']} fills"
                )
            lines.append("")
    if completed and not passed:
        lines.extend(("No confirmed candidates passed.", ""))
    if manifest.get("paper"):
        lines.extend(("## Paper campaigns", ""))
        for entry in manifest["paper"]:
            label = f"{one_line(entry['symbol'])} · {entry['status'].replace('_', ' ')}"
            if entry["status"] == "paper_error":
                label += f" · {one_line(entry['error'])}"
            lines.append(f"- {label}")
            for report in entry.get("reports", []):
                lines.append(
                    f"  - {candidate_name(report['candidate'])} · {report['state'].replace('_', ' ')} · "
                    f"{report['observed_calendar_days']} observed days · {report['completed_orders_with_fills']} filled orders"
                )
        lines.append("")
    lines.append(f"Run status · {manifest['status']}.")
    return "\n".join(lines) + "\n"
