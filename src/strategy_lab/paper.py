"""Enroll confirmed strategies, advance shadow portfolios, and reconcile paper fills."""

import json
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from itertools import pairwise
from pathlib import Path

from .backtest import ACCOUNTING_CONTEXT, BASIS_POINTS, ONE, ZERO, Bar, Costs, check_bar_order, model_fill_at_price
from .bar_csv import read_bars, utc_timestamp
from .confirmation_plan import METHOD, market_identity, parse_candidate, read_plan
from .paper_quotes import parse_quotes
from .paper_store import Event, apply_event, fills, ledger, open_order, read_campaign, replay_balance
from .reports import report_bytes
from .snapshots import sha256, verify_snapshot
from .strategies import Candidate, build_signal, strict_object, with_fields

MINIMUM_PAPER_DAYS = 14


def enroll(
    plan_path: Path, store: Path, *, candidate: Candidate | None, mode: str,
    start: datetime, now: datetime, feed: str | None, min_orders: int,
) -> tuple[Path, ...]:
    plan = read_plan(plan_path)
    receipt_path = plan_path.parent.parent / "confirmation_results" / plan_path.name
    receipt_bytes = receipt_path.read_bytes()
    receipt = json.loads(receipt_bytes)
    if (receipt.get("plan_id") != plan_path.stem or receipt.get("method") != METHOD
            or receipt.get("discovery_snapshot_id") != plan.discovery_snapshot_id
            or receipt.get("window_end") != plan.end.isoformat()):
        raise ValueError("confirmation result does not match the frozen plan")
    passed = {
        parse_candidate(item["candidate"]) for item in receipt["candidates"] if item["status"] == "passed"
    }
    if not passed.issubset(plan.candidates):
        raise ValueError("confirmation result contains a candidate outside the frozen plan")
    if candidate is not None and candidate not in passed:
        raise ValueError("paper enrollment requires a passed confirmation candidate")
    if mode not in ("shadow", "external", "manual-shadow") or min_orders < 2:
        raise ValueError("use shadow, external, or manual-shadow mode and require at least two completed orders")
    if mode == "manual-shadow" and (plan.market.get("venue") != "coinbase_spot"
                                     or plan.market.get("interval") != "1d"):
        raise ValueError("manual-shadow requires a confirmed Coinbase daily spot strategy")
    confirmation_feed = receipt["confirmation_feed"]
    paper_feed = confirmation_feed if feed is None else feed.strip()
    if not isinstance(paper_feed, str) or not paper_feed:
        raise ValueError("paper execution needs a named market data feed")

    outcomes = []
    for choice in sorted(passed, key=lambda item: (item.rule, item.lookback)):
        if candidate is not None and choice != candidate:
            continue
        identity = {"plan_id": plan_path.stem, "candidate": asdict(choice), "mode": mode}
        campaign_id = sha256(report_bytes(identity))
        path = store / f"{campaign_id}.sqlite3"
        settings = {
            **identity, "campaign_id": campaign_id, "start": start.isoformat(), "market": plan.market,
            "confirmation_feed": confirmation_feed, "paper_feed": paper_feed, "min_completed_orders": min_orders,
            "initial_cash": str(plan.initial_cash), "costs": asdict(plan.costs),
            "confirmation_sha256": sha256(receipt_bytes),
        }
        existed = path.is_file()
        if not existed and not plan.end <= now <= start:
            raise ValueError("schedule paper enrollment after confirmation and before the first scored open")
        payload = report_bytes(settings).decode("utf-8")
        with ledger(path, create=True) as connection:
            row = connection.execute("SELECT settings FROM campaign WHERE singleton=1").fetchone()
            if row is None:
                if not plan.end <= now <= start:
                    raise ValueError("schedule paper enrollment before the first scored open")
                connection.execute("INSERT INTO campaign VALUES (1, ?)", (payload,))
            elif row["settings"] != payload:
                raise ValueError("paper campaign already enrolled with different settings")
        outcomes.append(path)
    return tuple(outcomes)


def desired_side(target_long: bool, units: Decimal, cash: Decimal) -> str | None:
    if target_long and units == ZERO and cash > ZERO:
        return "buy"
    if not target_long and units > ZERO:
        return "sell"
    return None


def create_order(connection, campaign: dict, side: str, *, decision: datetime, issued: datetime,
                 reference: Decimal, cash: Decimal, units: Decimal) -> str:
    order_id = sha256(report_bytes({
        "campaign": campaign["campaign_id"], "side": side, "issued": issued, "decision": decision,
    }))[:32]
    connection.execute(
        "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, 'open')",
        (order_id, side, decision.isoformat(), issued.isoformat(), str(reference),
         str(cash if side == "buy" else ZERO), str(units if side == "sell" else ZERO)),
    )
    return order_id


def bar_from_row(row) -> Bar:
    return Bar(utc_timestamp(row["opened_at"]), utc_timestamp(row["closed_at"]),
               Decimal(row["open_price"]), Decimal(row["close_price"]))


def record_bar(connection, bar: Bar, *, now: datetime, snapshot_id: str, scored: bool) -> None:
    connection.execute(
        "INSERT INTO bars VALUES (?, ?, ?, ?, ?, ?, ?)",
        (bar.open_time.isoformat(), bar.close_time.isoformat(), str(bar.open_price),
         str(bar.close_price), now.isoformat(), snapshot_id, scored),
    )


def advance(path: Path, snapshot_path: Path, *, now: datetime, quotes: bytes | None = None) -> dict:
    snapshot = verify_snapshot(snapshot_path)
    incoming = read_bars(snapshot.raw_bars)
    for previous, current in pairwise(incoming):
        check_bar_order(previous, current)
    if not incoming or incoming[-1].close_time > now:
        raise ValueError("paper advance requires completed bars")

    with ledger(path) as connection, localcontext(ACCOUNTING_CONTEXT):
        campaign = read_campaign(connection)
        mode = campaign["mode"]
        if quotes is not None and mode != "manual-shadow":
            raise ValueError("quote logs require a manual-shadow campaign")
        sessions = parse_quotes(quotes, campaign["market"]["symbol"]) if quotes is not None else {}
        market = snapshot.market.copy()
        market["feed"] = campaign["confirmation_feed"]
        if (market_identity(market) != campaign["market"]
                or snapshot.market.get("feed") != campaign["paper_feed"]):
            raise ValueError("paper snapshot does not match the enrolled market and paper feed")
        candidate = parse_candidate(campaign["candidate"])
        start = utc_timestamp(campaign["start"])
        rows = connection.execute("SELECT * FROM bars ORDER BY opened_at").fetchall()
        history = tuple(bar_from_row(row) for row in rows)
        if history:
            indexed = {bar.open_time: index for index, bar in enumerate(incoming)}
            for known in history:
                if known.open_time in indexed and incoming[indexed[known.open_time]] != known:
                    raise ValueError("paper snapshot revises a previously observed bar")
            anchor = indexed.get(history[-1].open_time)
            if anchor is None:
                raise ValueError("paper snapshot must overlap the latest observed bar")
            tail = incoming[anchor + 1:]
        else:
            earlier = tuple(bar for bar in incoming if bar.close_time <= start)
            if len(earlier) < candidate.lookback + 1:
                raise ValueError("paper snapshot needs enough earlier bars for signal warmup")
            history = earlier[-candidate.lookback - 1:]
            for bar in history:
                record_bar(connection, bar, now=now, snapshot_id=snapshot.snapshot_id, scored=False)
            tail = tuple(bar for bar in incoming if bar.close_time > start)

        scored_tail = tuple(bar for bar in tail if bar.close_time > start)
        if scored_tail and not any(row["scored"] for row in rows) and scored_tail[0].open_time != start:
            raise ValueError("paper snapshot must cover the enrolled first open")
        if mode == "external" and not rows and now > start:
            raise ValueError("initialize the external paper campaign by the first scored open")
        if history[-1].close_time > start and not any(row["scored"] for row in rows):
            raise ValueError("paper warmup overlaps the scored window")

        signal = build_signal(candidate)
        previous = None
        for bar in history:
            target = signal(bar, previous)
            previous = bar
        book = replay_balance(connection, Decimal(campaign["initial_cash"]))
        costs = Costs(**{key: Decimal(value) for key, value in campaign["costs"].items()})
        new_opens = {bar.open_time for bar in scored_tail}
        for opened in sessions.keys() - new_opens:
            prior = connection.execute("SELECT payload FROM manual_sessions WHERE opened_at=?", (opened.isoformat(),)).fetchone()
            quote = sessions[opened]
            if prior is None or prior["payload"] != (report_bytes(asdict(quote)) if quote is not None else None):
                raise ValueError("quote log contains a revised or out-of-range session")
        if mode == "manual-shadow" and new_opens - sessions.keys():
            missing = min(new_opens - sessions.keys())
            raise ValueError(f"record a quote or an explicit skip for paper session {missing.isoformat()}")
        for bar in tail:
            check_bar_order(previous, bar)
            scored = bar.open_time >= start
            record_bar(connection, bar, now=now, snapshot_id=snapshot.snapshot_id, scored=scored)
            if scored and mode == "manual-shadow":
                if previous.close_time != bar.open_time or bar.close_time - bar.open_time != timedelta(days=1):
                    raise ValueError("manual-shadow requires consecutive daily Coinbase bars")
                quote = sessions[bar.open_time]
                if quote is not None and not bar.open_time <= quote.observed_at < bar.close_time:
                    raise ValueError("manual paper quote must follow the signal and fall within its execution session")
                connection.execute("INSERT INTO manual_sessions VALUES (?, ?)", (
                    bar.open_time.isoformat(), report_bytes(asdict(quote)) if quote is not None else None,
                ))
            else:
                quote = None
            if scored and (mode == "shadow" or quote is not None):
                side = desired_side(target, book.units, book.cash)
                if side is not None:
                    if quote is None:
                        execution = bar.open_time
                        reference = executable = bar.open_price
                    else:
                        execution = quote.observed_at
                        reference = (quote.bid + quote.ask) / 2
                        executable = quote.ask if side == "buy" else quote.bid
                    fill = model_fill_at_price(side, previous.close_time, execution, executable,
                                               cash=book.cash, quantity=book.units, costs=costs)
                    order_id = create_order(
                        connection, campaign, side, decision=previous.close_time, issued=previous.close_time,
                        reference=reference, cash=book.cash, units=book.units,
                    )
                    apply_event(connection, book, Event(
                        order_id, order_id, execution, "fill",
                        fill.quantity, fill.notional, fill.fee, fill.fill_price,
                    ), start=start, now=now)
            target = signal(bar, previous)
            previous = bar

        issued = connection.execute("SELECT 1 FROM orders WHERE decision_at=?", (previous.close_time.isoformat(),)).fetchone()
        if mode == "external" and not issued and open_order(connection) is None:
            side = desired_side(target, book.units, book.cash)
            if side is not None:
                create_order(connection, campaign, side, decision=previous.close_time, issued=now,
                             reference=previous.close_price, cash=book.cash, units=book.units)
        return summarize(connection, campaign)


def positive_decimal(value: object, label: str, *, allow_zero: bool = False) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < ZERO or (not allow_zero and amount == ZERO):
        raise ValueError(f"paper {label} must be finite and {'nonnegative' if allow_zero else 'positive'}")
    return amount


def parse_event(raw: object) -> Event:
    common = {"id", "order_id", "happened_at", "kind"}
    fields = {"quantity", "price", "fee", "terminal"} if isinstance(raw, dict) and raw.get("kind") == "fill" else set()
    entry = with_fields(raw, common | fields, "paper event")
    for key in ("id", "order_id", "happened_at", "kind"):
        if not isinstance(entry[key], str) or not entry[key]:
            raise ValueError(f"paper event needs a nonempty {key}")
    args = (entry["id"], entry["order_id"], utc_timestamp(entry["happened_at"]), entry["kind"])
    if entry["kind"] in ("canceled", "rejected"):
        return Event(*args)
    if entry["kind"] != "fill" or type(entry["terminal"]) is not bool:
        raise ValueError("paper event must be a fill with a boolean terminal flag, a cancellation, or a rejection")
    units = positive_decimal(entry["quantity"], "quantity")
    price = positive_decimal(entry["price"], "price")
    fee = positive_decimal(entry["fee"], "fee", allow_zero=True)
    return Event(*args, units, units * price, fee, price, entry["terminal"])


def import_events(path: Path, payload: bytes, *, now: datetime) -> dict:
    raw = json.loads(payload, object_pairs_hook=strict_object)
    if not isinstance(raw, list):
        raise ValueError("paper event file must contain a JSON array")
    with ledger(path) as connection, localcontext(ACCOUNTING_CONTEXT):
        campaign = read_campaign(connection)
        if campaign["mode"] != "external":
            raise ValueError("external events require an external paper campaign")
        book = replay_balance(connection, Decimal(campaign["initial_cash"]))
        start = utc_timestamp(campaign["start"])
        accepted = sum(apply_event(connection, book, parse_event(item), start=start, now=now) for item in raw)
        return {"new_events": accepted, "duplicate_events": len(raw) - accepted, **summarize(connection, campaign)}


def reconcile(path: Path, *, cash: Decimal, units: Decimal, observed: datetime, now: datetime) -> dict:
    cash = positive_decimal(cash, "cash", allow_zero=True)
    units = positive_decimal(units, "units", allow_zero=True)
    with ledger(path) as connection, localcontext(ACCOUNTING_CONTEXT):
        campaign = read_campaign(connection)
        if campaign["mode"] != "external":
            raise ValueError("external reconciliation requires an external paper campaign")
        count, last_event = connection.execute("SELECT COUNT(*), MAX(happened_at) FROM events").fetchone()
        mark, = connection.execute("SELECT MAX(closed_at) FROM bars WHERE scored=1").fetchone()
        boundary = max(utc_timestamp(value) for value in (campaign["start"], mark, last_event) if value)
        if not boundary <= observed <= now:
            raise ValueError("reconciliation must cover the latest scored bar and recorded event")
        book = replay_balance(connection, Decimal(campaign["initial_cash"]))
        match = cash == book.cash and units == book.units
        row = connection.execute(
            "SELECT cash, units, event_count, matches FROM reconciliations WHERE observed_at=?",
            (observed.isoformat(),),
        ).fetchone()
        record = (str(cash), str(units), count, int(match))
        if row is None:
            latest, = connection.execute("SELECT MAX(observed_at) FROM reconciliations").fetchone()
            if latest is not None and observed < utc_timestamp(latest):
                raise ValueError("new reconciliations must arrive in chronological order")
            connection.execute("INSERT INTO reconciliations VALUES (?, ?, ?, ?, ?)", (observed.isoformat(), *record))
        elif tuple(row) != record:
            raise ValueError("reconciliation timestamp already records different balances or events")
        return {"submitted_reconciliation_matches": match, **summarize(connection, campaign)}


def summarize(connection, campaign: dict) -> dict:
    book = replay_balance(connection, Decimal(campaign["initial_cash"]))
    closed = connection.execute("""
        SELECT DISTINCT orders.id, orders.side FROM orders JOIN events ON orders.id = events.order_id
        WHERE orders.status != 'open' AND events.kind = 'fill'
    """).fetchall()
    order = open_order(connection)
    mark = connection.execute("SELECT * FROM bars WHERE scored=1 ORDER BY opened_at DESC LIMIT 1").fetchone()
    count = connection.execute("SELECT COUNT(*) FROM bars WHERE scored=1").fetchone()[0]
    reconciliation = connection.execute("SELECT * FROM reconciliations ORDER BY observed_at DESC LIMIT 1").fetchone()
    event_count = connection.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    audit = fills(connection)
    completed = timedelta()
    if mark is not None:
        completed = utc_timestamp(mark["closed_at"]) - utc_timestamp(campaign["start"])

    blockers = []
    if completed < timedelta(days=MINIMUM_PAPER_DAYS):
        blockers.append("fewer_than_14_days_observed")
    if len(closed) < campaign["min_completed_orders"] or {row["side"] for row in closed} != {"buy", "sell"}:
        blockers.append("insufficient_completed_buy_and_sell_orders")
    if order is not None:
        blockers.append("open_order")
    if campaign["mode"] == "external" and (
        reconciliation is None or not reconciliation["matches"] or reconciliation["event_count"] != event_count
        or (mark is not None and reconciliation["observed_at"] < mark["closed_at"])
    ):
        blockers.append("external_reconciliation_required")

    fees = reference_value = observed_cost = modeled_cost = ZERO
    fee_rate = Decimal(campaign["costs"]["fee_bps"]) / BASIS_POINTS
    slip_rate = Decimal(campaign["costs"]["slippage_bps"]) / BASIS_POINTS
    for row in audit:
        reference = Decimal(row["reference_price"]) * Decimal(row["quantity"])
        notional = Decimal(row["notional"])
        fee = Decimal(row["fee"])
        direction = ONE if row["side"] == "buy" else -ONE
        fees += fee
        reference_value += reference
        observed_cost += direction * (notional - reference) + fee
        modeled_cost += reference * slip_rate + reference * (ONE + direction * slip_rate) * fee_rate
    report = {
        **campaign,
        "state": "ready_for_review" if not blockers else "observing", "review_blockers": blockers,
        "observed_calendar_days": completed.days, "scored_bars": count,
        "last_mark": dict(mark) if mark is not None else None,
        "cash": str(book.cash), "units": str(book.units),
        "equity_at_last_mark": str(book.cash + book.units * Decimal(mark["close_price"])) if mark else None,
        "open_order": dict(order) if order is not None else None,
        "reconciliation": dict(reconciliation) if reconciliation is not None else None,
        "completed_orders_with_fills": len(closed), "fill_count": len(audit), "fees_paid": str(fees),
        "execution_reference": {
            "shadow": "next_open", "external": "signal_close", "manual-shadow": "quote_midpoint",
        }[campaign["mode"]],
        "observed_shortfall_bps": str(observed_cost / reference_value * BASIS_POINTS) if reference_value else None,
        "modeled_shortfall_bps": str(modeled_cost / reference_value * BASIS_POINTS) if reference_value else None,
        "feed_differs_from_confirmation": campaign["paper_feed"] != campaign["confirmation_feed"],
    }
    if campaign["mode"] == "manual-shadow":
        quoted, total = connection.execute("SELECT COUNT(payload), COUNT(*) FROM manual_sessions").fetchone()
        latest = connection.execute("SELECT payload FROM manual_sessions WHERE payload IS NOT NULL ORDER BY opened_at DESC LIMIT 1").fetchone()
        report.update(quoted_sessions=quoted, skipped_sessions=total - quoted,
                      last_operator_quote=json.loads(latest["payload"]) if latest else None)
    return report


def status(path: Path, *, details: bool = False) -> dict:
    with ledger(path) as connection, localcontext(ACCOUNTING_CONTEXT):
        report = summarize(connection, read_campaign(connection))
        if details:
            report["orders"] = [dict(row) for row in connection.execute("SELECT * FROM orders ORDER BY rowid")]
            report["events"] = [json.loads(row["payload"]) for row in connection.execute(
                "SELECT payload FROM events ORDER BY rowid"
            )]
        return report
