"""Import daily stock bars against an explicit exchange session schedule."""

from datetime import datetime
from pathlib import Path

from .bar_csv import SESSION_COLUMNS, csv_rows, read_bars, utc_timestamp
from .snapshots import Session, Snapshot, Source, save_snapshot, validate_coverage, validate_sessions


def read_sessions(raw: bytes) -> tuple[Session, ...]:
    sessions = []
    for line, row in csv_rows(raw, SESSION_COLUMNS):
        try:
            sessions.append(Session(utc_timestamp(row["open_time"]), utc_timestamp(row["close_time"])))
        except (ValueError, OverflowError) as exc:
            raise ValueError(f"session CSV line {line}: {exc}") from exc
    result = tuple(sessions)
    validate_sessions(result)
    return result


def import_stock_csv(
    bars_path: Path,
    sessions_path: Path,
    store: Path,
    *,
    symbol: str,
    feed: str,
    adjustment: str,
    as_of: datetime,
    protect_from: datetime | None = None,
) -> Snapshot:
    if as_of.utcoffset() is None:
        raise ValueError("as_of must include a timezone")
    if not symbol.strip() or not feed.strip():
        raise ValueError("stock symbol and feed must be non-empty")
    if adjustment not in {"raw", "split", "total-return"}:
        raise ValueError("stock adjustment must be raw, split, or total-return")

    raw_bars = bars_path.read_bytes()
    raw_sessions = sessions_path.read_bytes()
    sessions = read_sessions(raw_sessions)
    completed_sessions = tuple(session for session in sessions if session.close_time <= as_of)
    bars = read_bars(raw_bars)
    if protect_from is not None and any(bar.open_time >= protect_from for bar in bars):
        raise ValueError("stock discovery CSV contains bars from a protected confirmation window")
    completed_bars = validate_coverage(
        (bar for bar in bars if bar.close_time <= as_of),
        completed_sessions,
    )
    return save_snapshot(
        store,
        completed_bars,
        market={
            "asset_class": "equity",
            "symbol": symbol,
            "feed": feed,
            "adjustment": adjustment,
            "interval": "1d",
        },
        coverage={
            "schedule": "supplied_sessions",
            "expected_sessions": len(completed_sessions),
            "excluded_unclosed_sessions": len(sessions) - len(completed_sessions),
        },
        sources=[
            Source("stock_bars", bars_path.name, raw_bars),
            Source("stock_sessions", sessions_path.name, raw_sessions),
        ],
    )
