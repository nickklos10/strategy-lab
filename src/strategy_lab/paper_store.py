"""Transactional order and fill ledger for an isolated paper campaign."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .backtest import ZERO
from .reports import report_bytes

SCHEMA = """
CREATE TABLE IF NOT EXISTS campaign (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bars (
    opened_at TEXT PRIMARY KEY, closed_at TEXT NOT NULL,
    open_price TEXT NOT NULL, close_price TEXT NOT NULL,
    observed_at TEXT NOT NULL, snapshot_id TEXT NOT NULL, scored INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS manual_sessions (
    opened_at TEXT PRIMARY KEY REFERENCES bars(opened_at), payload BLOB
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY, side TEXT NOT NULL, decision_at TEXT NOT NULL, issued_at TEXT NOT NULL,
    reference_price TEXT NOT NULL, budget TEXT NOT NULL, units TEXT NOT NULL, status TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_order ON orders((1)) WHERE status = 'open';
CREATE UNIQUE INDEX IF NOT EXISTS one_order_per_decision ON orders(decision_at);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
    happened_at TEXT NOT NULL, kind TEXT NOT NULL,
    quantity TEXT NOT NULL, notional TEXT NOT NULL, fee TEXT NOT NULL,
    price TEXT NOT NULL, payload BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS reconciliations (
    observed_at TEXT PRIMARY KEY, cash TEXT NOT NULL, units TEXT NOT NULL,
    event_count INTEGER NOT NULL, matches INTEGER NOT NULL
);
"""


@dataclass
class Balance:
    cash: Decimal
    units: Decimal = ZERO

    def post(self, side: str, units: Decimal, notional: Decimal, fee: Decimal) -> None:
        if side == "buy":
            cash, quantity = self.cash - (notional + fee), self.units + units
        else:
            cash, quantity = self.cash + (notional - fee), self.units - units
        if cash < ZERO or quantity < ZERO:
            raise ValueError("paper fill would overdraw cash or sell more units than held")
        self.cash, self.units = cash, quantity


@dataclass(frozen=True)
class Event:
    id: str
    order_id: str
    happened_at: datetime
    kind: str
    quantity: Decimal = ZERO
    notional: Decimal = ZERO
    fee: Decimal = ZERO
    price: Decimal = ZERO
    terminal: bool = True


@contextmanager
def ledger(path: Path, *, create: bool = False) -> Iterator[sqlite3.Connection]:
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.is_file():
        raise ValueError(f"paper campaign does not exist: {path}")
    connection = sqlite3.connect(path, timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        if create:
            connection.executescript(SCHEMA)
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
    finally:
        connection.close()


def read_campaign(connection: sqlite3.Connection) -> dict:
    row = connection.execute("SELECT settings FROM campaign WHERE singleton=1").fetchone()
    if row is None:
        raise ValueError("paper campaign has no enrollment")
    return json.loads(row["settings"])


def fills(connection: sqlite3.Connection) -> list[sqlite3.Row]:
    return connection.execute("""
        SELECT events.*, orders.side, orders.reference_price FROM events
        JOIN orders ON orders.id = events.order_id
        WHERE events.kind = 'fill' ORDER BY events.rowid
    """).fetchall()


def replay_balance(connection: sqlite3.Connection, cash: Decimal) -> Balance:
    book = Balance(cash)
    for row in fills(connection):
        book.post(row["side"], Decimal(row["quantity"]), Decimal(row["notional"]), Decimal(row["fee"]))
    return book


def open_order(connection: sqlite3.Connection) -> sqlite3.Row | None:
    return connection.execute("SELECT * FROM orders WHERE status='open'").fetchone()


def apply_event(
    connection: sqlite3.Connection, book: Balance, event: Event, *, start: datetime, now: datetime
) -> bool:
    payload = report_bytes(asdict(event))
    duplicate = connection.execute("SELECT payload FROM events WHERE id=?", (event.id,)).fetchone()
    if duplicate is not None:
        if duplicate["payload"] != payload:
            raise ValueError(f"paper event ID has conflicting contents: {event.id}")
        return False

    order = open_order(connection)
    if order is None or order["id"] != event.order_id:
        raise ValueError(f"paper event is missing a matching open order: {event.order_id}")
    if not max(start, datetime.fromisoformat(order["issued_at"])) <= event.happened_at <= now:
        raise ValueError("paper event time must follow enrollment and order issuance")
    previous = connection.execute("SELECT happened_at FROM events ORDER BY rowid DESC LIMIT 1").fetchone()
    if previous is not None and event.happened_at < datetime.fromisoformat(previous["happened_at"]):
        raise ValueError("new paper events must arrive in chronological order")

    if event.kind == "fill":
        book.post(order["side"], event.quantity, event.notional, event.fee)
    connection.execute(
        "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (event.id, event.order_id, event.happened_at.isoformat(), event.kind, str(event.quantity),
         str(event.notional), str(event.fee), str(event.price), payload),
    )
    if event.terminal:
        status = "filled" if event.kind == "fill" else event.kind
        connection.execute("UPDATE orders SET status=? WHERE id=?", (status, order["id"]))
    return True
