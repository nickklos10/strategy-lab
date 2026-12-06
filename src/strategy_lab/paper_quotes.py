"""Operator-recorded Coinbase quotes and explicit skipped paper sessions."""

import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .bar_csv import utc_timestamp
from .strategies import strict_object, with_fields


@dataclass(frozen=True)
class Quote:
    observed_at: datetime
    bid: Decimal
    ask: Decimal


def parse_quotes(payload: bytes, product: str) -> dict[datetime, Quote | None]:
    data = with_fields(json.loads(payload, object_pairs_hook=strict_object), {"product", "sessions"}, "quote log")
    if data["product"] != product or not isinstance(data["sessions"], list):
        raise ValueError("quote log must name the enrolled Coinbase product and include a sessions list")
    sessions = {}
    for item in data["sessions"]:
        entry = with_fields(item, {"session_open", "quote"}, "manual paper session")
        if not isinstance(entry["session_open"], str):
            raise ValueError("session_open must be a timestamp string")
        opened = utc_timestamp(entry["session_open"])
        if opened in sessions:
            raise ValueError("quote log contains a duplicate session")
        quote = entry["quote"]
        if quote is None:
            sessions[opened] = None
            continue
        quote = with_fields(quote, {"observed_at", "bid", "ask"}, "manual paper quote")
        if not isinstance(quote["observed_at"], str):
            raise ValueError("observed_at must be a timestamp string")
        if not all(isinstance(quote[key], str) for key in ("bid", "ask")):
            raise ValueError("quote prices must be decimal strings")
        try:
            bid, ask = Decimal(quote["bid"]), Decimal(quote["ask"])
        except InvalidOperation as exc:
            raise ValueError("quote prices must be decimal strings") from exc
        if not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
            raise ValueError("quote prices must satisfy 0 < bid <= ask")
        sessions[opened] = Quote(utc_timestamp(quote["observed_at"]), bid, ask)
    return sessions
