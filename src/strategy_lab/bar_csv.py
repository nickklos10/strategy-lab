"""Read and write the backtest's shared bar interchange format."""

import csv
import io
from collections.abc import Iterator
from datetime import datetime, timezone
from decimal import Decimal, DecimalException

from .backtest import Bar

BAR_COLUMNS = ("open_time", "close_time", "open", "close")
SESSION_COLUMNS = ("open_time", "close_time")


def csv_rows(raw: bytes, columns: tuple[str, ...]) -> Iterator[tuple[int, dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True)
    header = reader.fieldnames
    if header is None or len(header) != len(columns) or set(header) != set(columns):
        raise ValueError(f"CSV must have exactly these columns: {', '.join(columns)}")
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ValueError(f"CSV line {reader.line_num}: expected {len(columns)} values")
        yield reader.line_num, row


def utc_timestamp(text: str) -> datetime:
    value = datetime.fromisoformat(text.strip())
    if value.utcoffset() is None:
        raise ValueError("timestamps must include a timezone")
    return value.astimezone(timezone.utc)


def read_bars(raw: bytes) -> tuple[Bar, ...]:
    bars = []
    for line, row in csv_rows(raw, BAR_COLUMNS):
        try:
            bars.append(Bar(
                utc_timestamp(row["open_time"]),
                utc_timestamp(row["close_time"]),
                Decimal(row["open"].strip()),
                Decimal(row["close"].strip()),
            ))
        except (ValueError, DecimalException, OverflowError) as exc:
            raise ValueError(f"CSV line {line}: {exc}") from exc
    return tuple(bars)


def write_bars(bars: tuple[Bar, ...]) -> bytes:
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(BAR_COLUMNS)
    writer.writerows(
        (bar.open_time.isoformat(), bar.close_time.isoformat(), bar.open_price, bar.close_price)
        for bar in bars
    )
    return output.getvalue().encode("utf-8")
