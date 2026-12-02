"""Answers the bot's code computes (the AI only picks the action — ``omai/agent.py``). Quantities, never costs.

* staff / custodian: their own warehouse (OMAI's book there, else SAP's picture of it);
* checker / manager / accountant / owner: every warehouse;
* IT: no quantities at all (IT sees no company figures) — only which places know the item.
"""

from __future__ import annotations

from collections import defaultdict
from html import escape

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from omai.ledger import available, positions
from omai.models import ExternalBalance, Item, Location, Role, User

COND_UZ = {"saleable": "сотувга", "damaged": "шикастланган", "quarantine": "карантин", "expired": "муддати ўтган"}
SOURCE_UZ = {"sap": "SAP", "1c": "1С", "billz": "Billz"}
MAX_ITEMS = 5


def find_items(s: Session, query: str, limit: int = 8) -> list[Item]:
    """Exact code / barcode first, else every word of the query in the name or the code."""
    q = (query or "").strip()
    if not q:
        return []
    exact = s.scalars(select(Item).where(or_(func.lower(Item.sku) == q.lower(), Item.barcode == q,
                                             func.lower(Item.sap_code) == q.lower()))).all()
    if exact:
        return list(exact)[:limit]
    words = [w for w in q.lower().split() if len(w) >= 2][:5]
    if not words:
        return []
    stmt = select(Item)
    for w in words:
        stmt = stmt.where(or_(func.lower(Item.name).contains(w), func.lower(Item.sku).contains(w)))
    return list(s.scalars(stmt.order_by(Item.sku).limit(limit)))


def _fmt(x: float) -> str:
    return f"{x:g}"


def stock_text(s: Session, viewer: User, query: str, location: str | None = None) -> str:
    items = find_items(s, query)
    if not items:
        return (f"«{escape(query or '')}» бўйича товар топилмади. Артикулини (масалан 010-02810-10) ёки номидан бир-икки "
                "сўзни ёзинг.")
    role = Role(viewer.role)
    own_only = role in (Role.staff, Role.custodian) and viewer.location_code
    if own_only:
        location = viewer.location_code
    locs = {loc.code: loc for loc in s.scalars(select(Location))}
    out: list[str] = []
    for item in items[:MAX_ITEMS]:
        out.append(f"<b>{escape(item.sku)}</b> — {escape(item.name or '')}")
        if role == Role.it:
            places = sorted({eb.location_code for eb in s.scalars(select(ExternalBalance).where(
                ExternalBalance.sku == item.sku, ExternalBalance.qty != 0))})
            out.append("  бор жойлар: " + (", ".join(places) if places else "маълумот йўқ") +
                       " (IT учун миқдорлар кўрсатилмайди)")
            continue
        book: dict[str, dict[tuple[str, str], float]] = defaultdict(lambda: defaultdict(float))
        for p in positions(s, sku=item.sku):
            if p["qty"] > 0 and (location is None or p["loc"] == location):
                book[p["loc"]][(p["bin"], p["cond"])] += p["qty"]
        for code in sorted(book):
            loc = locs.get(code)
            if loc is None or loc.movement_source != "omai":
                continue
            by_shelf = [f"{escape(b) if b else 'жавонсиз'} {_fmt(q)}" for (b, c), q in sorted(book[code].items())
                        if c == "saleable"]
            other = [f"{COND_UZ.get(c, c)} {_fmt(q)}" for (b, c), q in sorted(book[code].items()) if c != "saleable"]
            out.append(f"  OMAI {escape(code)}: сотувга бўш {_fmt(available(s, item.sku, code))}"
                       + (f" ({', '.join(by_shelf)})" if by_shelf else "") + (f"; {', '.join(other)}" if other else ""))
        ext = s.scalars(select(ExternalBalance).where(ExternalBalance.sku == item.sku)).all()
        per_source: dict[str, list[str]] = defaultdict(list)
        for eb in sorted(ext, key=lambda e: e.location_code):
            if eb.qty == 0 or (location is not None and eb.location_code != location):
                continue
            per_source[eb.source].append(f"{escape(eb.location_code)} — {_fmt(eb.qty)}")
        for src in ("sap", "1c", "billz"):
            if per_source.get(src):
                out.append(f"  {SOURCE_UZ[src]}: " + ", ".join(per_source[src][:12])
                           + (f" ва яна {len(per_source[src]) - 12} та" if len(per_source[src]) > 12 else ""))
        if not book and not per_source:
            out.append("  " + (f"{escape(location)} да йўқ" if location else "ҳеч қаерда қолдиқ йўқ"))
    if len(items) > MAX_ITEMS:
        out.append(f"…ва яна {len(items) - MAX_ITEMS} та ўхшаш товар. Аниқроқ ёзинг ёки артикулни юборинг.")
    if own_only:
        out.append(f"<i>{escape(viewer.location_code)} омбори бўйича.</i>")
    out.append("<i>OMAI — омборчилар сканерлагани; SAP / 1С / Billz — ўша тизимдаги охирги ҳолат.</i>")
    return "\n".join(out)
