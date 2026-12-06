"""Publish and read immutable, operator-selected paper campaign summaries."""

import json
import re
from decimal import localcontext
from pathlib import Path

from .backtest import ACCOUNTING_CONTEXT
from .confirmation_plan import parse_candidate
from .paper import bar_from_row, summarize
from .paper_store import ledger, read_campaign
from .reports import report_bytes
from .snapshots import put_immutable, sha256
from .strategies import build_signal

REVIEW_ID = re.compile(r"[a-f0-9]{64}")
REPORT_FIELDS = (
    "campaign_id", "plan_id", "confirmation_sha256", "market", "candidate", "mode", "start",
    "state", "review_blockers", "observed_calendar_days", "scored_bars", "fill_count",
    "completed_orders_with_fills", "costs", "fees_paid", "execution_reference", "cash", "units",
    "equity_at_last_mark", "observed_shortfall_bps", "modeled_shortfall_bps", "feed_differs_from_confirmation",
)


def publish_review(campaign_path: Path, store: Path) -> dict:
    with ledger(campaign_path) as connection, localcontext(ACCOUNTING_CONTEXT):
        campaign = read_campaign(connection)
        status = summarize(connection, campaign)
        report = {"schema_version": 1, "kind": "paper_review", **{key: status[key] for key in REPORT_FIELDS}}
        report["last_scored_close"] = None
        report["last_scored_snapshot_id"] = None
        report["strategy_target_at_last_close"] = None
        mark = status["last_mark"]
        if mark is not None:
            candidate = parse_candidate(campaign["candidate"])
            rows = connection.execute(
                "SELECT * FROM bars ORDER BY opened_at DESC LIMIT ?", (candidate.lookback + 1,),
            ).fetchall()
            signal = build_signal(candidate)
            previous = None
            for row in reversed(rows):
                bar = bar_from_row(row)
                target = signal(bar, previous)
                previous = bar
            report["last_scored_close"] = mark["closed_at"]
            report["last_scored_snapshot_id"] = mark["snapshot_id"]
            report["strategy_target_at_last_close"] = "long" if target else "cash"
        last_fill = connection.execute("""
            SELECT orders.side, orders.decision_at, events.happened_at, events.price,
                   events.quantity, events.fee FROM events JOIN orders ON orders.id = events.order_id
            WHERE events.kind='fill' ORDER BY events.rowid DESC LIMIT 1
        """).fetchone()
        report["last_paper_fill"] = dict(last_fill) if last_fill is not None else None
        if campaign["mode"] == "manual-shadow":
            report.update({key: status[key] for key in ("quoted_sessions", "skipped_sessions", "last_operator_quote")})
    payload = report_bytes(report)
    review_id = sha256(payload)
    path = store / f"{review_id}.json"
    put_immutable(path, payload)
    return {"review_id": review_id, "path": str(path), "state": report["state"]}


def get_review(store: Path, review_id: str) -> dict:
    if not REVIEW_ID.fullmatch(review_id):
        raise ValueError("expected a SHA-256 paper review ID")
    path = store / f"{review_id}.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError("paper review is not published")
    with path.open("rb") as handle:
        payload = handle.read(65_537)
    if len(payload) > 65_536 or sha256(payload) != review_id:
        raise ValueError("paper review does not match its published hash or size limit")
    report = json.loads(payload)
    if not isinstance(report, dict) or report.get("kind") != "paper_review" or report.get("schema_version") != 1:
        raise ValueError("expected a published paper review")
    return {**report, "review_id": review_id}


def list_reviews(store: Path, offset: int, limit: int) -> dict:
    if offset < 0 or not 1 <= limit <= 50:
        raise ValueError("use a nonnegative offset and a review page size from 1 to 50")
    files = sorted(
        path.stem for path in store.glob("*.json")
        if REVIEW_ID.fullmatch(path.stem) and not path.is_symlink() and path.is_file()
    )
    reviews = []
    for review_id in files[offset:offset + limit]:
        review = get_review(store, review_id)
        reviews.append({key: review[key] for key in (
            "review_id", "campaign_id", "market", "candidate", "state", "last_scored_close",
        )})
    next_offset = offset + limit if offset + limit < len(files) else None
    return {"reviews": reviews, "next_offset": next_offset}
