"""Validate market coverage and persist immutable, content-addressed snapshots."""

import hashlib
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

from .backtest import Bar
from .bar_csv import write_bars


@dataclass(frozen=True)
class Session:
    open_time: datetime
    close_time: datetime


@dataclass(frozen=True)
class Source:
    role: str
    locator: str
    content: bytes


@dataclass(frozen=True)
class Snapshot:
    snapshot_id: str
    manifest: Path
    bars: Path
    bar_count: int


@dataclass(frozen=True)
class VerifiedSnapshot:
    raw_bars: bytes
    snapshot_id: str
    market: dict[str, str]


def validate_sessions(sessions: tuple[Session, ...]) -> None:
    if not sessions:
        raise ValueError("at least one completed session is required")
    previous = None
    for session in sessions:
        if session.open_time >= session.close_time:
            raise ValueError(f"session open must precede close: {session.open_time.isoformat()}")
        if previous is not None and session.open_time < previous.close_time:
            raise ValueError("sessions must be chronological and non-overlapping")
        previous = session


def validate_coverage(bars: Iterable[Bar], sessions: tuple[Session, ...]) -> tuple[Bar, ...]:
    """Return bars in session order when every expected bar is present exactly once."""
    validate_sessions(sessions)
    expected = {session.open_time: session.close_time for session in sessions}
    observations = {}
    for bar in bars:
        if bar.open_time in observations:
            raise ValueError(f"duplicate bar at {bar.open_time.isoformat()}")
        if expected.get(bar.open_time) != bar.close_time:
            raise ValueError(
                f"unexpected bar or mismatched session at {bar.open_time.isoformat()}"
            )
        observations[bar.open_time] = bar
    missing = [time.isoformat() for time in expected if time not in observations]
    if missing:
        raise ValueError(f"missing {len(missing)} expected bar(s), first at {missing[0]}")
    return tuple(observations[session.open_time] for session in sessions)


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def put_immutable(path: Path, content: bytes) -> None:
    """Publish a complete object atomically, including during concurrent replays."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError(f"content-addressed object differs from expected bytes: {path.name}")
        return
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        staging = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            try:
                os.link(staging, path)
            except FileExistsError:
                if path.read_bytes() != content:
                    raise ValueError(
                        f"content-addressed object differs from expected bytes: {path.name}"
                    ) from None
        finally:
            staging.unlink(missing_ok=True)


def save_snapshot(
    store: Path,
    bars: tuple[Bar, ...],
    *,
    market: dict[str, str],
    coverage: dict[str, str | int],
    sources: Iterable[Source],
) -> Snapshot:
    raw_entries = []
    for source in sources:
        digest = sha256(source.content)
        object_path = f"raw/{digest}"
        put_immutable(store / object_path, source.content)
        raw_entries.append({
            "role": source.role,
            "locator": source.locator,
            "sha256": digest,
            "object": object_path,
        })

    normalized = write_bars(bars)
    digest = sha256(normalized)
    bars_path = store / f"bars/{digest}.csv"
    put_immutable(bars_path, normalized)
    manifest_bytes = (json.dumps({
        "schema_version": 1,
        "market": market,
        "coverage": {
            **coverage,
            "first_open": bars[0].open_time.isoformat(),
            "last_close": bars[-1].close_time.isoformat(),
        },
        "sources": raw_entries,
        "bars": {"sha256": digest, "object": f"bars/{digest}.csv", "rows": len(bars)},
    }, indent=2, sort_keys=True) + "\n").encode("utf-8")
    snapshot_id = sha256(manifest_bytes)
    manifest = store / f"snapshots/{snapshot_id}.json"
    put_immutable(manifest, manifest_bytes)
    return Snapshot(snapshot_id, manifest, bars_path, len(bars))


def verify_snapshot(manifest: Path) -> VerifiedSnapshot:
    """Read the normalized input and verify its binding to a stored snapshot."""
    manifest_bytes = manifest.read_bytes()
    snapshot_id = sha256(manifest_bytes)
    if manifest.parent.name != "snapshots" or manifest.name != f"{snapshot_id}.json":
        raise ValueError("snapshot manifest path does not match its content hash")
    metadata = json.loads(manifest_bytes)
    if not isinstance(metadata, dict) or metadata.get("schema_version") != 1:
        raise ValueError("unsupported snapshot manifest schema")
    bars = metadata.get("bars")
    digest = bars.get("sha256") if isinstance(bars, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("snapshot is missing a valid bar digest")
    object_path = f"bars/{digest}.csv"
    if bars.get("object") != object_path:
        raise ValueError("snapshot bar path does not match its content hash")
    raw = (manifest.parent.parent / object_path).read_bytes()
    if sha256(raw) != digest:
        raise ValueError("snapshot bar contents fail SHA-256 verification")
    market = metadata.get("market")
    if not isinstance(market, dict) or any(not isinstance(value, str) for value in market.values()):
        raise ValueError("snapshot is missing valid market metadata")
    return VerifiedSnapshot(raw, snapshot_id, market)


def load_snapshot(manifest: Path) -> tuple[bytes, str]:
    snapshot = verify_snapshot(manifest)
    return snapshot.raw_bars, snapshot.snapshot_id
