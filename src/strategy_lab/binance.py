"""Daily Binance Spot bars from the public archives or market data REST API."""

import csv
import io
import json
import re
from collections.abc import Callable, Iterator
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, DecimalException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen
from zipfile import ZipFile

from .backtest import Bar
from .snapshots import Session, Snapshot, Source, save_snapshot, sha256, validate_coverage

ARCHIVE_URL = "https://data.binance.vision/data/spot"
REST_URL = "https://data-api.binance.vision/api/v3/klines"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DAY = timedelta(days=1)
REST_PAGE_DAYS = 1000
MICROSECOND_TIMESTAMP = 100_000_000_000_000

Fetch = Callable[[str], bytes]


def fetch_public(url: str) -> bytes:
    try:
        with urlopen(url, timeout=20) as response:
            return response.read()
    except HTTPError as exc:
        raise OSError(f"Binance request returned HTTP {exc.code}: {url}") from exc


def midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, timezone.utc)


def kline_time(raw: int | str, *, inclusive_end: bool = False) -> datetime:
    if type(raw) not in (int, str):
        raise ValueError("Binance kline timestamps must be integers")
    ticks = int(raw) + int(inclusive_end)
    if ticks >= MICROSECOND_TIMESTAMP:
        return EPOCH + timedelta(microseconds=ticks)
    return EPOCH + timedelta(milliseconds=ticks)


def decode_kline(row: list[int | str]) -> Bar:
    if len(row) != 12:
        raise ValueError("a Binance kline must contain 12 fields")
    try:
        if not isinstance(row[1], str) or not isinstance(row[4], str):
            raise ValueError("Binance kline prices must be decimal strings")
        bar = Bar(kline_time(row[0]), kline_time(row[6], inclusive_end=True),
                  Decimal(row[1]), Decimal(row[4]))
    except (ValueError, DecimalException, OverflowError) as exc:
        raise ValueError(f"invalid Binance kline: {exc}") from exc
    if bar.open_time != midnight(bar.open_time.date()) or bar.close_time - bar.open_time != DAY:
        raise ValueError(f"expected a UTC daily Binance kline at {bar.open_time.isoformat()}")
    return bar


def archive_batches(start: date, end: date, today: date) -> Iterator[tuple[str, str]]:
    """Use monthly files for full months once the monthly archive should exist."""
    day = start
    while day < end:
        next_month = (day.replace(day=28) + timedelta(days=4)).replace(day=1)
        if day.day == 1 and next_month <= end and (today - next_month).days >= 7:
            yield "monthly", day.isoformat()[:7]
            day = next_month
        else:
            yield "daily", day.isoformat()
            day += DAY


def read_archive(symbol: str, frequency: str, label: str, fetch: Fetch) -> tuple[list[Bar], list[Source]]:
    stem = f"{symbol}-1d-{label}"
    name = f"{stem}.zip"
    url = f"{ARCHIVE_URL}/{frequency}/klines/{symbol}/1d/{name}"
    checksum_url = f"{url}.CHECKSUM"
    archive = fetch(url)
    checksum = fetch(checksum_url)
    parts = checksum.decode("ascii").split()
    if len(parts) != 2 or parts[1].removeprefix("*") != name or parts[0].lower() != sha256(archive):
        raise ValueError(f"Binance archive checksum mismatch: {name}")
    expected = f"{stem}.csv"
    with ZipFile(io.BytesIO(archive)) as compressed:
        if compressed.namelist() != [expected]:
            raise ValueError(f"unexpected archive members in {name}")
        lines = io.StringIO(compressed.read(expected).decode("utf-8"), newline="")
        bars = [decode_kline(row) for row in csv.reader(lines, strict=True)]
    return bars, [Source("binance_archive", url, archive), Source("binance_checksum", checksum_url, checksum)]


def read_rest_page(symbol: str, start: date, end: date, fetch: Fetch) -> tuple[list[Bar], Source]:
    query = urlencode({
        "symbol": symbol,
        "interval": "1d",
        "startTime": (midnight(start) - EPOCH) // timedelta(milliseconds=1),
        "endTime": (midnight(end) - EPOCH) // timedelta(milliseconds=1) - 1,
        "limit": REST_PAGE_DAYS,
    })
    url = f"{REST_URL}?{query}"
    raw = fetch(url)
    rows = json.loads(raw)
    if not isinstance(rows, list) or any(not isinstance(row, list) for row in rows):
        raise ValueError("expected a list of Binance REST klines")
    return [decode_kline(row) for row in rows], Source("binance_klines", url, raw)


def ingest_binance(
    symbol: str,
    start: date,
    end: date,
    store: Path,
    *,
    source: str,
    as_of: datetime,
    fetch: Fetch = fetch_public,
    protect_from: datetime | None = None,
) -> Snapshot:
    if not re.fullmatch(r"[A-Z0-9]{2,30}", symbol):
        raise ValueError("Binance symbol must be uppercase ASCII letters and digits")
    if source not in {"archive", "rest"}:
        raise ValueError("Binance source must be archive or rest")
    if as_of.utcoffset() is None:
        raise ValueError("as_of must include a timezone")
    today = as_of.astimezone(timezone.utc).date()
    last = min(today, end)
    if start >= last:
        raise ValueError("date range must contain at least one completed UTC day")
    sessions = tuple(
        Session(midnight(start + timedelta(days=i)), midnight(start + timedelta(days=i + 1)))
        for i in range((last - start).days)
    )

    bars = []
    sources = []
    if source == "archive":
        for frequency, label in archive_batches(start, last, today):
            chunk, inputs = read_archive(symbol, frequency, label, fetch)
            bars.extend(chunk)
            sources.extend(inputs)
    else:
        page_start = start
        while page_start < last:
            page_end = page_start + timedelta(days=min(REST_PAGE_DAYS, (last - page_start).days))
            chunk, raw = read_rest_page(symbol, page_start, page_end, fetch)
            bars.extend(chunk)
            sources.append(raw)
            page_start = page_end

    if protect_from is not None and any(bar.open_time >= protect_from for bar in bars):
        raise ValueError("Binance discovery response contains bars from a protected confirmation window")
    completed = validate_coverage((bar for bar in bars if bar.close_time <= as_of), sessions)
    return save_snapshot(
        store,
        completed,
        market={
            "asset_class": "crypto",
            "venue": "binance_spot",
            "symbol": symbol,
            "feed": source,
            "adjustment": "raw",
            "interval": "1d",
        },
        coverage={
            "schedule": "utc_daily",
            "requested_start": start.isoformat(),
            "requested_end_exclusive": end.isoformat(),
            "effective_end_exclusive": last.isoformat(),
            "expected_sessions": len(sessions),
        },
        sources=sources,
    )
