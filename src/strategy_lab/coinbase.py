"""Completed daily spot candles from the public Coinbase Advanced Trade API."""

import json
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, DecimalException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from .backtest import Bar
from .snapshots import Session, Snapshot, Source, save_snapshot, validate_coverage

PRODUCTS_URL = "https://api.coinbase.com/api/v3/brokerage/market/products"
PAGE_DAYS = 350
DAY = timedelta(days=1)
FEED = "advanced_trade_public"


def market_metadata(symbol: str) -> dict[str, str]:
    return {
        "asset_class": "crypto", "venue": "coinbase_spot", "symbol": symbol,
        "feed": FEED, "adjustment": "raw", "interval": "1d",
    }


def fetch_public(url: str) -> bytes:
    try:
        with urlopen(url, timeout=20) as response:
            return response.read()
    except HTTPError as exc:
        raise OSError(f"Coinbase request returned HTTP {exc.code}: {url}") from exc


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, timezone.utc)


def decode_candle(raw: object) -> Bar:
    if not isinstance(raw, dict) or any(not isinstance(raw.get(key), str) for key in ("start", "open", "close")):
        raise ValueError("Coinbase candle must contain string start, open, and close fields")
    if not re.fullmatch(r"[0-9]{1,12}", raw["start"]):
        raise ValueError("Coinbase candle start must be an integer Unix timestamp in seconds")
    try:
        opened = datetime.fromtimestamp(int(raw["start"]), timezone.utc)
        bar = Bar(opened, opened + DAY, Decimal(raw["open"]), Decimal(raw["close"]))
    except (DecimalException, OSError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid Coinbase candle: {exc}") from exc
    if opened != midnight(opened.date()):
        raise ValueError(f"expected a UTC daily Coinbase candle at {opened.isoformat()}")
    return bar


def ingest_coinbase(
    symbol: str,
    start: date,
    end: date,
    store: Path,
    *,
    as_of: datetime,
    fetch: Callable[[str], bytes] = fetch_public,
    protect_from: datetime | None = None,
) -> Snapshot:
    if not re.fullmatch(r"[A-Z0-9]{1,20}-[A-Z0-9]{1,20}", symbol):
        raise ValueError("Coinbase product must be an uppercase BASE-QUOTE symbol")
    if as_of.utcoffset() is None:
        raise ValueError("as_of must include a timezone")
    last = min(as_of.astimezone(timezone.utc).date(), end)
    if start >= last:
        raise ValueError("date range must contain at least one completed UTC day")

    product_url = f"{PRODUCTS_URL}/{symbol}"
    product = json.loads(fetch(product_url))
    if not isinstance(product, dict) or product.get("product_id") != symbol or product.get("product_type") != "SPOT":
        raise ValueError(f"Coinbase did not return the requested spot product: {symbol}")

    bars = []
    sources = []
    day = start
    while day < last:
        page_days = min(PAGE_DAYS, (last - day).days)
        page_start = midnight(day)
        page_end = page_start + timedelta(days=page_days)
        query = urlencode({
            "start": int(page_start.timestamp()),
            "end": int(page_end.timestamp()) - 1,
            "granularity": "ONE_DAY",
            "limit": PAGE_DAYS,
        })
        url = f"{product_url}/candles?{query}"
        raw = fetch(url)
        payload = json.loads(raw)
        if not isinstance(payload, dict) or not isinstance(payload.get("candles"), list):
            raise ValueError("Coinbase response must contain a candles list")
        candles = [decode_candle(candle) for candle in payload["candles"]]
        if protect_from is not None and any(bar.close_time > protect_from for bar in candles):
            raise ValueError("Coinbase discovery response contains bars from a protected confirmation window")
        opens = (page_start + i * DAY for i in range(page_days))
        sessions = tuple(Session(opened, opened + DAY) for opened in opens)
        bars.extend(validate_coverage((bar for bar in candles if bar.close_time <= as_of), sessions))
        sources.append(Source("coinbase_candles", url, raw))
        day = page_end.date()

    return save_snapshot(
        store,
        tuple(bars),
        market=market_metadata(symbol),
        coverage={
            "schedule": "utc_daily",
            "requested_start": start.isoformat(),
            "requested_end_exclusive": end.isoformat(),
            "effective_end_exclusive": last.isoformat(),
            "expected_sessions": len(bars),
        },
        sources=sources,
    )
