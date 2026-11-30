"""SAP Business One, read from mgmg's database — option (b) of docs/backend.md §3, chosen by the owner 24.11.2026.

mgmg-api already receives the SAP gateway's push every 30 min and keeps it (``stock_history``,
``sap_gateway_snapshots``). OMAI reads it as the login role ``omai_reader``, which may only call five fixed functions
in the schema ``omai_feed`` (``scripts/mgmg_reader.sql``): no tables, no writes, read-only transactions, 20 s per
query. They return codes, names, warehouse codes and quantities — never prices or values.

Every 15 min (``routine.every_15``):

* **Items:** SAP is the item master. Every inventory item of the latest products push, and every item in SAP's stock,
  exists in OMAI with ``sku = sap_code = ItemCode``; SAP's name and barcode are kept up to date. Items are never
  deleted here.
* **Stock:** SAP's latest stock picture → ``external_balances`` (source ``sap``), compared, never booked. The picture
  is complete (zeros are left out), so whatever SAP no longer lists is 0.
* **Freshness:** the time of the gateway's last stock push, not the time OMAI read it — if the gateway PC stops, OMAI
  sees SAP go stale even though mgmg's database still answers.

* **Open sales orders** (``omai_feed.sap_orders``, since 27.11.2026): each SAP order × warehouse → one
  ``DispatchOrder`` «SAP <DocNum>» (``-<warehouse>`` when one order ships from several), lines = what is still to
  deliver (``OpenQty``). No customer name or price comes through. A new order waits for its release (CASH / the
  approver) like any other — no pick task before that. An order SAP no longer lists (delivered or closed there) that
  OMAI hasn't started: ``closed_in_sap``; one already released: an exception for the manager, never closed silently.

* **Movements** (``omai_feed.sap_moves``, the last 45 days; they arrive since the gateway PC update of 27.11.2026).
  OMAI remembers when it first saw each line (``SapMoveSeen``): a line seen before a warehouse switched to OMAI is
  already inside that warehouse's opening. Only at warehouses OMAI runs (``movement_source = omai``, the pilot):

  - **Into the warehouse** (purchase receipt OPDN, goods receipt OIGN, a transfer from a warehouse SAP runs): an
    expected arrival «SAP кирим / кўчириш <DocNum>», already posted in SAP, and a receive task for the warehouse lead.
    Only the staff's scans are booked (``warehouse.receive``); short / over / damaged go the normal way. A document
    cancelled in SAP closes its expectation, or opens an exception if something was already received against it.
  - **Out of the warehouse** (transfer, goods issue OIGE): per item, SAP's outgoing quantity is compared with what
    staff scanned out of that warehouse since 3 days before the first such document. Short → exception
    ``sap_out_unscanned``; it closes once the scans cover it, or when the SAP document is cancelled.

  Warehouses SAP runs are compared by their stock picture only; their movements aren't booked (OMAI keeps no book
  there — that would need an opening balance per warehouse).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from omai.config import settings
from omai.connectors.sap_b1 import ingest_stock
from omai.models import (DispatchOrder, ExpectedReceipt, Item, Location, Movement, MovementLine, SapMoveSeen,
                         now_utc)
from omai.sources import mark_success

STOCK_TOOLS = ("stock_items", "stock_value")


class FeedError(RuntimeError):
    pass


def read() -> dict[str, Any]:
    import psycopg

    url = settings.mgmg_sap_reader_url.get_secret_value()
    if not url:
        raise FeedError("MGMG_SAP_READER_URL is not set")
    try:
        with psycopg.connect(url, connect_timeout=10, options="-c default_transaction_read_only=on") as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT tool, last_at FROM omai_feed.sap_pushed()")
                pushed = dict(cur.fetchall())
                cur.execute("SELECT item_code, item_name, whs_code, on_hand FROM omai_feed.sap_stock()")
                stock = cur.fetchall()
                cur.execute("SELECT item_code, item_name, group_name, barcode, uom, inventory_item, active "
                            "FROM omai_feed.sap_items()")
                items = cur.fetchall()
                cur.execute("SELECT kind, doc_entry, line_num, doc_num, doc_date, item_code, quantity, from_whs, "
                            "to_whs, cancelled FROM omai_feed.sap_moves(current_date - 45)")
                moves = cur.fetchall()
                orders = None
                try:
                    cur.execute("SELECT doc_entry, doc_num, line_num, whs_code, item_code, open_qty "
                                "FROM omai_feed.sap_orders()")
                    orders = cur.fetchall()
                except psycopg.errors.UndefinedFunction:   # mgmg_reader.sql not re-run yet: orders just skipped
                    conn.rollback()
    except psycopg.Error as exc:   # the class only: a libpq message can carry the host or the user
        raise FeedError(f"mgmg database: {type(exc).__name__}") from None
    return {"pushed": pushed, "stock": stock, "items": items, "moves": moves, "orders": orders}


def _text(value: object, limit: int) -> str | None:
    text = str(value or "").strip()
    return text[:limit] if text else None


def upsert_items(s: Session, items: list[tuple], stock: list[tuple]) -> dict:
    out = {"created": 0, "updated": 0}
    wanted: dict[str, dict] = {}
    for code, name, _group, barcode, _uom, inventory_item, _active in items:
        code = _text(code, 60)
        if code and inventory_item is not False:
            wanted[code] = {"name": _text(name, 300), "barcode": _text(barcode, 60)}
    for code, name, _whs, _qty in stock:
        code = _text(code, 60)
        if code and code not in wanted:
            wanted[code] = {"name": _text(name, 300), "barcode": None}
    by_sap = {i.sap_code: i for i in s.scalars(select(Item).where(Item.sap_code.is_not(None)))}
    for code, w in wanted.items():
        item = by_sap.get(code) or s.get(Item, code)
        if item is None:
            s.add(Item(sku=code, name=w["name"] or code, sap_code=code, barcode=w["barcode"]))
            out["created"] += 1
            continue
        new = {"sap_code": item.sap_code or code, "name": w["name"] or item.name, "barcode": w["barcode"] or item.barcode}
        if any(getattr(item, k) != v for k, v in new.items()):
            for k, v in new.items():
                setattr(item, k, v)
            out["updated"] += 1
    s.flush()
    return out


ORDER_PREFIX = "SAP "


def sync_orders(s: Session, rows: list[tuple]) -> dict:
    """SAP's open sales-order lines → OMAI dispatch orders (one per order × warehouse)."""
    from omai.connectors.ingest import upsert_order
    from omai.ledger import audit, raise_exception

    out = {"orders": 0, "closed_in_sap": 0, "flagged": 0}
    grouped: dict[tuple, list[dict]] = {}
    per_doc: dict[object, set] = {}
    for doc_entry, doc_num, _line, whs, item, open_qty in rows:
        whs, item = _text(whs, 40), _text(item, 60)
        if not (doc_entry and whs and item) or not open_qty or float(open_qty) <= 0:
            continue
        grouped.setdefault((doc_entry, doc_num or doc_entry, whs), []).append({"sku": item, "qty": float(open_qty)})
        per_doc.setdefault(doc_entry, set()).add(whs)
    wanted = set()
    for (doc_entry, doc_num, whs), lines in grouped.items():
        ref = f"{ORDER_PREFIX}{doc_num}" + (f"-{whs}" if len(per_doc[doc_entry]) > 1 else "")
        wanted.add(ref)
        upsert_order(s, "sap", ref, whs, "", lines)
        out["orders"] += 1
    s.flush()
    for o in s.scalars(select(DispatchOrder).where(DispatchOrder.order_ref.like(f"{ORDER_PREFIX}%"),
                                                   DispatchOrder.status == "open")):
        if o.order_ref in wanted:
            continue
        if o.release_status == "approved":
            raise_exception(s, "order_closed_in_sap", o.order_ref,
                            f"{o.order_ref}: SAP'да ёпилган, OMAI'да эса чиқаришга рухсат берилган — текширинг",
                            severity="medium")
            out["flagged"] += 1
        else:
            o.status = "closed_in_sap"
            audit(s, None, "order.closed_in_sap", o.order_ref)
            out["closed_in_sap"] += 1
    return out


MOVE_LABEL = {"receipt": "кирим", "goods_receipt": "кирим", "transfer": "кўчириш", "goods_issue": "чиқим"}
INBOUND = ("receipt", "goods_receipt")
OUT_WINDOW = timedelta(days=3)      # staff may scan a dispatch a few days before SAP's document is entered


def _utc(d: datetime | None) -> datetime | None:
    return None if d is None else (d if d.tzinfo else d.replace(tzinfo=UTC))


def _omai_run(s: Session) -> dict[str, tuple[Location, datetime | None]]:
    """SAP WhsCode → (the warehouse OMAI runs there, when its SAP opening was booked)."""
    out = {}
    for loc in s.scalars(select(Location).where(Location.movement_source == "omai", Location.sap_whs.is_not(None))):
        opened = s.scalar(select(func.min(Movement.posted_at)).join(MovementLine)
                          .where(Movement.kind == "opening", MovementLine.to_loc == loc.code))
        out[loc.sap_whs] = (loc, _utc(opened))
    return out


def sync_moves(s: Session, rows: list[tuple], now: datetime | None = None) -> dict:
    """SAP's movement lines at the warehouses OMAI runs: incoming → expected arrivals, outgoing → checked against
    the staff's scans. Nothing is booked from SAP here."""
    from omai import routine
    from omai.connectors.ingest import map_item
    from omai.ledger import audit, raise_exception, resolve_exception

    now = now or now_utc()
    out = {"lines": len(rows), "first_seen": 0, "expected": 0, "receive_tasks": 0, "closed": 0, "flagged": 0,
           "unscanned": 0}
    seen = {r.key: r for r in s.scalars(select(SapMoveSeen))}
    first_read = not seen
    for kind, doc_entry, line_num, *_rest in rows:
        key = f"{kind}:{doc_entry}:{line_num}"
        if key not in seen:
            seen[key] = SapMoveSeen(key=key, first_seen_at=now, baseline=first_read)
            s.add(seen[key])
            out["first_seen"] += 1
    s.flush()
    run = _omai_run(s)
    if not run:
        return out

    def after_opening(key: str, whs: str, doc_date) -> bool:
        _loc, opened = run[whs]
        row = seen[key]
        if row.baseline:      # on OMAI's first read, only a document dated after the switch day is surely new
            return opened is not None and doc_date is not None and doc_date > opened.astimezone(settings.tz).date()
        return opened is None or _utc(row.first_seen_at) > opened

    incoming: dict[tuple, dict] = {}       # (kind, doc_entry) → {"num", "locs": {code: {sku: qty}}, "cancelled"}
    outgoing: dict[tuple, dict] = {}       # (loc code, sku) → {"qty", "since", "docs"}
    out_cancelled: set[tuple] = set()
    for kind, doc_entry, line_num, doc_num, doc_date, item_code, qty, from_whs, to_whs, cancelled in rows:
        key = f"{kind}:{doc_entry}:{line_num}"
        item = map_item(s, "sap", str(item_code or "").strip()) if item_code else None
        if item is None or not qty:
            continue
        into = to_whs in run and (kind in INBOUND or (kind == "transfer" and from_whs not in run))
        if into:
            doc = incoming.setdefault((kind, doc_entry), {"num": doc_num or doc_entry, "locs": {}, "cancelled": False})
            doc["cancelled"] |= bool(cancelled)
            loc = run[to_whs][0]
            lines = doc["locs"].setdefault(loc.code, {})
            if not cancelled and after_opening(key, to_whs, doc_date):
                lines[item.sku] = lines.get(item.sku, 0.0) + abs(float(qty))
        if from_whs in run and kind in ("transfer", "goods_issue"):
            loc = run[from_whs][0]
            if cancelled:
                out_cancelled.add((loc.code, item.sku))
            elif after_opening(key, from_whs, doc_date):
                o = outgoing.setdefault((loc.code, item.sku), {"qty": 0.0, "since": doc_date, "docs": set()})
                o["qty"] += abs(float(qty))
                o["since"] = min(o["since"], doc_date) if o["since"] and doc_date else (o["since"] or doc_date)
                o["docs"].add(f"{MOVE_LABEL[kind]} {doc_num or doc_entry}")

    touched: set[str] = set()
    for (kind, _entry), doc in incoming.items():
        for code, lines in doc["locs"].items():
            ref = f"SAP {MOVE_LABEL[kind]} {doc['num']}" + (f"-{code}" if len(doc["locs"]) > 1 else "")
            existing = {e.sku: e for e in s.scalars(select(ExpectedReceipt).where(ExpectedReceipt.po_ref == ref))}
            if doc["cancelled"]:
                for e in existing.values():
                    if e.status not in ("expected", "partial"):
                        continue
                    if e.qty_received:
                        raise_exception(s, "sap_receipt_cancelled", f"{ref}:{e.sku}",
                                        f"{ref}: SAP'да бекор қилинган, лекин {e.qty_received:g} × {e.sku} қабул "
                                        f"қилинган — текширинг", severity="medium")
                        out["flagged"] += 1
                    else:
                        e.status = "closed"
                        audit(s, None, "expected.cancelled_in_sap", ref, sku=e.sku)
                        out["closed"] += 1
                continue
            for sku, qty in lines.items():
                e = existing.get(sku)
                if e is None:
                    s.add(ExpectedReceipt(po_ref=ref, sku=sku, location_code=code, qty_expected=qty, due_at=now,
                                          erp_posted=True))
                    audit(s, None, "expected.from_sap", ref, sku=sku)
                    out["expected"] += 1
                    touched.add(code)
                elif e.status in ("expected", "partial") and e.qty_expected != qty:
                    e.qty_expected = qty            # the document was edited in SAP
    s.flush()
    for code in touched:
        out["receive_tasks"] += routine.receiving_tasks(s, s.get(Location, code), now + timedelta(hours=4))

    from omai.models import Exception_
    for (code, sku), o in outgoing.items():
        first = o["since"] or (now - timedelta(days=45)).date()
        since = datetime.combine(first, datetime.min.time(), tzinfo=settings.tz) - OUT_WINDOW
        scanned = s.scalar(select(func.coalesce(func.sum(MovementLine.qty), 0.0)).join(Movement).where(
            Movement.source == "omai", Movement.event_time >= since, MovementLine.sku == sku,
            MovementLine.from_loc == code, (MovementLine.to_loc.is_(None)) | (MovementLine.to_loc != code))) or 0.0
        ref = f"{code}:{sku}"
        if scanned + 1e-6 < o["qty"]:
            raise_exception(s, "sap_out_unscanned", ref,
                            f"SAP'да {code} дан {o['qty']:g} × {sku} чиқим бор ({', '.join(sorted(o['docs']))}), "
                            f"OMAI'да {float(scanned):g} таси сканерланган — текширинг", severity="medium",
                            sap_qty=o["qty"], scanned=float(scanned))
            out["unscanned"] += 1
        else:
            resolve_exception(s, "sap_out_unscanned", ref, "staff scans cover SAP's outgoing documents")
    for exc in s.scalars(select(Exception_).where(Exception_.kind == "sap_out_unscanned", Exception_.status == "open")):
        code, _, sku = (exc.ref or "").partition(":")
        if (code, sku) not in outgoing and (code, sku) in out_cancelled:
            resolve_exception(s, "sap_out_unscanned", exc.ref, "SAP document cancelled")
    return out


def sync(s: Session, data: dict[str, Any] | None = None) -> dict:
    data = data if data is not None else read()
    pushes = [t for k, t in data["pushed"].items() if k in STOCK_TOOLS and t]
    if not pushes:
        raise FeedError("no SAP stock push in mgmg's database yet")
    out = {"items": upsert_items(s, data["items"], data["stock"])}
    rows = [{"ItemCode": c, "WhsCode": w, "OnHand": float(q or 0)} for c, _n, w, q in data["stock"] if c and w]
    # an empty picture is a failed push, not "SAP has nothing": never zero everything on it
    out["stock"] = ingest_stock(s, rows, complete=bool(rows))
    if data.get("orders") is not None:
        out["orders"] = sync_orders(s, data["orders"])
    if data.get("moves") is not None:
        out["moves"] = sync_moves(s, data["moves"])
    last = max(pushes)
    last = last if last.tzinfo else last.replace(tzinfo=UTC)
    mark_success(s, "sap", at=last.astimezone(UTC))
    out["pushed_minutes_ago"] = round((datetime.now(UTC) - last).total_seconds() / 60)
    return out


def main() -> None:
    """``python -m omai.connectors.mgmg_feed`` in the Render Shell: counts only. ``--sync`` also runs one sync."""
    import sys

    data = read()
    ages = {k: round((datetime.now(UTC) - v).total_seconds() / 60) for k, v in data["pushed"].items() if v}
    print(f"stock rows={len(data['stock'])} items={len(data['items'])} SAP movement lines (45 days)="
          f"{len(data['moves']) if data.get('moves') is not None else '?'} open order lines={len(data['orders']) if data.get('orders') is not None else '?'} last push (min ago)={ages}")
    if "--sync" in sys.argv:
        from omai.db import init_db, session_scope

        init_db()
        with session_scope() as s:
            print(sync(s, data))


if __name__ == "__main__":
    main()
