"""OMAI's places and the manager's steps — everything the old shell scripts (``load_master``, ``count_day``) did, now
automatic or one tap in the bot (02.12.2026, the owner: no Render shell).

* ``ensure`` (at every start and every 15 minutes): the 18 SAP warehouses (SAP's own codes) and the transit state
  exist; the four 1C склад links found on 24.11 are kept. Items come from SAP by ``connectors/mgmg_feed.py``.
* ``switch_to_omai``: a manager / the owner hands a warehouse to OMAI from the bot — OMAI's book starts from SAP's
  current stock there (one ``opening`` movement per item, no shelf yet), then staff scans rule it.
* ``start_count``: the first count of a warehouse OMAI runs is the baseline, by item across the whole warehouse (nothing
  is on a shelf yet); later ones are the cycle counts due (A weekly, B monthly, C quarterly) or the whole warehouse.
* ``add_bins``: shelves by a range («G01-G20») or by name («FLOOR»).
"""

from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from omai import counting
from omai.ledger import StockError, audit, positions
from omai.models import Bin, Count, ExternalBalance, Location, MovementLine, User

# SAP WhsCode → (name people read, kind). Stock held by a person or rented out (15, 16) is "technician"; customs (02)
# is "staging". Names are OMAI's own (Uzbek Cyrillic); SAP's names stay in SAP.
WAREHOUSES: dict[str, tuple[str, str]] = {
    "01": ("Асосий омборхона", "warehouse"),
    "02": ("Божхона", "staging"),
    "03": ("Гармин-Бодомзор", "store"),
    "04": ("Гармин-Абай", "store"),
    "05": ("Гармин-Минор", "store"),
    "06": ("Носоз маҳсулот (Гармин)", "warehouse"),
    "07": ("Эҳтиёт қисмлар", "warehouse"),
    "08": ("Шоурум", "showroom"),
    "09": ("Гармин заҳиралари (Танита)", "warehouse"),
    "10": ("Гармин Амбасадор", "store"),
    "11": ("Лондри Юнусобод", "store"),
    "12": ("Лондри Олмазор", "store"),
    "13": ("Спотх", "warehouse"),
    "15": ("Сотувчи заҳираси", "technician"),
    "16": ("Примус: ижарадаги товарлар", "technician"),
    "20": ("Инвентарлар", "warehouse"),
    "G.A._01": ("Гармин Абай (G.A._01)", "store"),
    "G.A._02": ("Гармин Танита (G.A._02)", "store"),
}
OPEN_COUNT = ("open", "counting", "recount", "review")


class MasterError(ValueError):
    """A step that can't be done now — the message says why, in Uzbek Cyrillic, for the person who tapped."""


def ensure(s: Session) -> dict[str, int]:
    out = {"created": 0}
    if s.get(Location, "TRANSIT") is None:
        s.add(Location(code="TRANSIT", name="Йўлда", kind="transit"))
        out["created"] += 1
    for code, (name, kind) in WAREHOUSES.items():
        loc = s.get(Location, code)
        if loc is None:
            s.add(Location(code=code, name=name, kind=kind, sap_whs=code))
            out["created"] += 1
        elif not loc.sap_whs:
            loc.sap_whs = code
    s.flush()
    return out


def run_by_omai(s: Session) -> list[Location]:
    return list(s.scalars(select(Location).where(Location.movement_source == "omai", Location.active.is_(True))
                          .order_by(Location.code)))


def warehouses(s: Session) -> list[Location]:
    """Every place stock is kept, OMAI's first, then by code (transit left out)."""
    rows = s.scalars(select(Location).where(Location.active.is_(True), Location.kind != "transit")).all()
    return sorted(rows, key=lambda loc: (loc.movement_source != "omai", loc.code))


# ----------------------------------------------------------------- switch a warehouse to OMAI
def switch_preview(s: Session, code: str) -> dict[str, int]:
    """What the switch would do (counts only)."""
    loc = _location(s, code)
    rows = s.scalars(select(ExternalBalance).where(ExternalBalance.source == "sap",
                                                   ExternalBalance.location_code == loc.code)).all()
    return {"items": len(rows), "positive": sum(1 for r in rows if r.qty > 0), "negative": sum(1 for r in rows if r.qty < 0)}


def switch_to_omai(s: Session, code: str, actor: User) -> dict[str, int]:
    """Hand a warehouse to OMAI: its book starts from SAP's current stock there; from now on staff scans rule it.

    One ``opening`` movement per item with stock (no shelf yet), recorded once (``opening:<code>:<sku>``). The
    baseline blind count then checks it; every difference goes the normal way (recount, cause, approval). Nothing here
    changes SAP. Refused when SAP is stale, when the warehouse already has movements in OMAI, or when it is OMAI's.
    """
    from omai.ledger import Line, record
    from omai.sources import is_stale

    loc = _location(s, code)
    if loc.movement_source == "omai":
        raise MasterError(f"{loc.code} аллақачон OMAI'да")
    if s.scalar(select(MovementLine.id).where((MovementLine.to_loc == loc.code) | (MovementLine.from_loc == loc.code))):
        raise MasterError(f"{loc.code} да OMAI'да ҳаракатлар бор — ўтказиб бўлмайди")
    if is_stale(s, "sap"):
        raise MasterError("SAP маълумоти эскирган — SAP янгилангач қайта уриниб кўринг")
    positive = [r for r in s.scalars(select(ExternalBalance).where(ExternalBalance.source == "sap",
                                                                   ExternalBalance.location_code == loc.code))
                if r.qty > 0]
    for r in positive:
        record(s, idem_key=f"opening:{loc.code}:{r.sku}", source="sap", kind="opening",
               lines=[Line(sku=r.sku, qty=r.qty, to_loc=loc.code, to_cond="saleable")],
               doc_ref=f"SAP opening {loc.code}", strict=False, note="opening balance from SAP", actor=actor.id)
    loc.movement_source = "omai"
    audit(s, actor.id, "location_switched_to_omai", loc.code, opening_items=len(positive))
    return {"opening_items": len(positive)}


# ----------------------------------------------------------------- shelves
def expand(specs: list[str]) -> list[str]:
    """``G01-G20`` → G01 … G20 (padding kept); anything else as given, upper case."""
    out: list[str] = []
    for spec in specs:
        m = re.fullmatch(r"([A-Za-zА-Яа-я]*)(\d+)[-–]\1?(\d+)", spec.strip())
        if m:
            prefix, a, b = m.group(1).upper(), m.group(2), m.group(3)
            if int(b) < int(a) or int(b) - int(a) > 500:
                raise MasterError(f"«{spec}»: оралиқ нотўғри (500 тагача)")
            width = len(a) if a.startswith("0") or len(a) == len(b) else 0
            out += [f"{prefix}{n:0{width}d}" for n in range(int(a), int(b) + 1)]
        elif spec.strip():
            out.append(spec.strip().upper()[:40])
    return list(dict.fromkeys(out))


def add_bins(s: Session, code: str, text: str) -> dict[str, int]:
    loc = _location(s, code)
    names = expand(re.split(r"[\s,;]+", text.strip()))
    if not names:
        raise MasterError("Жавон номлари йўқ. Масалан: G01-G20 FLOOR")
    have = {b.code for b in s.scalars(select(Bin).where(Bin.location_code == loc.code))}
    new = [n for n in names if n not in have]
    for name in new:
        s.add(Bin(location_code=loc.code, code=name))
    s.flush()
    return {"asked": len(names), "added": len(new), "total": len(have | set(names))}


def bins_of(s: Session, code: str) -> list[str]:
    return [b.code for b in s.scalars(select(Bin).where(Bin.location_code == code, Bin.active.is_(True))
                                      .order_by(Bin.code))]


# ----------------------------------------------------------------- counts
def open_count(s: Session, code: str) -> Count | None:
    return s.scalar(select(Count).where(Count.location_code == code, Count.status.in_(OPEN_COUNT)))


def start_count(s: Session, code: str, counter: User, checker: User, deadline: datetime, actor: User) -> Count:
    """The next count of a warehouse OMAI runs: the baseline (by item, whole warehouse) until one is closed, then the
    cycle counts due — or every shelf when nothing is due."""
    loc = _location(s, code)
    if loc.movement_source != "omai":
        raise MasterError(f"{loc.code} ҳали OMAI'да эмас — аввал «OMAI'га ўтказиш»")
    if open_count(s, loc.code):
        raise MasterError(f"{loc.code} да очиқ санаш бор — аввал уни тугатинг")
    if counter.id == checker.id:
        raise MasterError("Текширувчи санаган кишидан бошқа одам бўлиши керак")
    held = [p for p in positions(s, loc=loc.code) if p["qty"] > 0]
    if not held:
        raise MasterError(f"{loc.code} да OMAI ҳисобида товар йўқ — санайдиган нарса йўқ")
    closed_before = s.scalar(select(Count.id).where(Count.location_code == loc.code, Count.status == "closed"))
    unshelved = any(p["bin"] == "" for p in held)
    try:
        if not closed_before or unshelved:
            c = counting.create(s, location=loc.code, counter=counter, checker=checker, deadline=deadline,
                                kind="baseline" if not closed_before else "full", bins=[""] if unshelved else None)
        else:
            due = counting.due_items(s, loc.code, deadline, 10_000)
            c = counting.create(s, location=loc.code, counter=counter, checker=checker, deadline=deadline,
                                skus=due or None, kind="cycle" if due else "full")
    except StockError as exc:
        raise MasterError(str(exc)) from None
    audit(s, actor.id, "count_started", c.id, location=loc.code, kind=c.kind, lines=len(c.lines))
    return c


def _location(s: Session, code: str) -> Location:
    loc = s.get(Location, code)
    if loc is None or not loc.active or loc.kind == "transit":
        raise MasterError(f"«{code}» омбори топилмади")
    return loc
