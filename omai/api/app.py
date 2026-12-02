"""OMAI HTTP API: the work pages (Telegram Mini Apps), the owner dashboard, the bot's webhook, the SAP push.

Sign-in is by Telegram (``POST /auth/telegram`` with the Mini App's signed data — ``omai/webapp.py``): no logins, PINs or
web admin page (02.12.2026). People and roles come from mgmg-agents' Admin Bot (``omai/people.py``)."""

from __future__ import annotations

import hmac
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from fastapi import BackgroundTasks, Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from omai.ledger import KIND_UZ
from omai import approvals, auth, counting, insights, tasks, warehouse
from omai.config import settings
from omai.db import SessionLocal, init_db, session_scope
from omai.ledger import StockError, available, balance
from omai.models import (APPROVER_ROLES, COST_ROLES, OPEN_TASK_STATES, Approval, Count, Exception_, Role, Task,
                         User, now_utc)
from omai.sources import freshness

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="OMAI Virtual Warehouse Manager", version="0.1.0")


@app.on_event("startup")
def _startup() -> None:
    init_db()
    from omai import master, people

    with session_scope() as s:
        master.ensure(s)                     # the SAP warehouses exist (no shell step)
        print(f"people: {people.refresh(s, force=True)}", flush=True)
    if settings.run_scheduler:
        from omai.routine import start_scheduler
        from omai.telegram_bot import register_webhook
        app.state.scheduler = start_scheduler()
        print(f"telegram: {register_webhook()}", flush=True)


# ----------------------------------------------------------------- plumbing
def db() -> Iterator[Session]:
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def current_user(authorization: str = Header(default=""), s: Session = Depends(db)) -> User:
    token = authorization.removeprefix("Bearer ").strip()
    uid = auth.verify(token) if token else None
    user = s.get(User, uid) if uid else None
    if user is None or not user.active:
        raise HTTPException(401, "тизимга киринг")
    return user


def need(*roles: Role):
    def dep(user: User = Depends(current_user)) -> User:
        if Role(user.role) not in roles:
            raise HTTPException(403, f"лавозим керак: {', '.join(r.value for r in roles)}")
        return user
    return dep


def guard(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except (StockError, tasks.TaskError) as exc:
        raise HTTPException(409, str(exc)) from exc


def task_json(t: Task) -> dict:
    return {"id": t.id, "kind": t.kind, "title": t.title, "location": t.location_code, "state": t.state,
            "deadline": t.deadline.isoformat(), "original_deadline": t.original_deadline.isoformat(),
            "priority": t.priority, "urgent": t.urgent, "overdue": tasks.is_overdue(t), "ref": t.ref,
            "result_required": t.result_required, "accepting_role": t.accepting_role, "blocker": t.blocker,
            "assignee_id": t.assignee_id}


# ----------------------------------------------------------------- pages
@app.get("/")
def workspace() -> FileResponse:
    return FileResponse(STATIC / "workspace.html")


@app.get("/owner")
def owner_page() -> FileResponse:
    return FileResponse(STATIC / "owner.html")


@app.get("/health")
def health(s: Session = Depends(db)) -> dict:
    return {"ok": True, "sources": freshness(s), "at": now_utc().isoformat()}


# ----------------------------------------------------------------- auth (Telegram Mini App)
class TelegramIn(BaseModel):
    init_data: str


@app.post("/auth/telegram")
def auth_telegram(body: TelegramIn, s: Session = Depends(db)) -> dict:
    """The page opened inside Telegram sends ``Telegram.WebApp.initData``; checked with OMAI's bot token."""
    from omai import people, webapp

    tg = webapp.verify(body.init_data, settings.omai_telegram_bot_token.get_secret_value())
    if tg is None:
        raise HTTPException(401, "OMAI ботидан очинг")
    user = people.by_telegram(s, tg["id"])
    if user is None:
        raise HTTPException(403, "Сиз OMAI'га уланмагансиз: IT Admin Bot'да сизга омбор ролини беради")
    return {"token": auth.issue(user.id), "user": {"id": user.id, "name": user.name, "role": user.role,
                                                 "role_label": people.label(user)}}


@app.get("/me")
def me(user: User = Depends(current_user)) -> dict:
    from omai import people

    return {"id": user.id, "name": user.name, "role": user.role, "role_label": people.label(user),
            "location": user.location_code}


# ----------------------------------------------------------------- tasks
@app.get("/me/tasks")
def my_tasks(user: User = Depends(current_user), s: Session = Depends(db)) -> list[dict]:
    states = [st.value for st in OPEN_TASK_STATES] + ["submitted"]
    q = select(Task).where(Task.state.in_(states))
    if Role(user.role) in (Role.staff, Role.custodian, Role.checker, Role.it):
        q = q.where(Task.assignee_id == user.id)
    return [task_json(t) for t in s.scalars(q.order_by(Task.priority, Task.deadline))]


class ActIn(BaseModel):
    note: str = ""
    evidence: dict | None = None


@app.post("/tasks/{task_id}/{action}")
def task_action(task_id: str, action: str, body: ActIn, user: User = Depends(current_user),
                s: Session = Depends(db)) -> dict:
    t = s.get(Task, task_id)
    if t is None:
        raise HTTPException(404)
    return task_json(guard(tasks.act, s, t, action, user, body.note, body.evidence))


class RescheduleIn(BaseModel):
    deadline: datetime
    reason: str


@app.post("/tasks/{task_id}/reschedule")
def task_reschedule(task_id: str, body: RescheduleIn, user: User = Depends(current_user),
                    s: Session = Depends(db)) -> dict:
    t = s.get(Task, task_id)
    return task_json(guard(tasks.reschedule, s, t, body.deadline, user, body.reason))


# ----------------------------------------------------------------- stock
@app.get("/stock")
def stock(user: User = Depends(current_user), s: Session = Depends(db)) -> list[dict]:
    return insights.stock_rows(s, user)


@app.get("/stock/{sku}/{loc}")
def stock_one(sku: str, loc: str, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    return {"sku": sku, "loc": loc, "on_hand": balance(s, sku=sku, loc=loc), "available": available(s, sku, loc),
            "pick_plan": warehouse.pick_plan(s, sku, loc, 10 ** 9)}


def user_from_query(t: str = "", authorization: str = Header(default=""), s: Session = Depends(db)) -> User:
    """A file Telegram downloads itself (``WebApp.downloadFile``) can't carry a header: the session token comes in the
    address instead (the same 12-hour signed token)."""
    token = t or authorization.removeprefix("Bearer ").strip()
    uid = auth.verify(token) if token else None
    user = s.get(User, uid) if uid else None
    if user is None or not user.active:
        raise HTTPException(401, "OMAI ботидан очинг")
    return user


@app.get("/reports/stock.xlsx")
def stock_xlsx(user: User = Depends(user_from_query), s: Session = Depends(db)) -> Response:
    return Response(insights.excel(insights.stock_rows(s, user)),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=omai-stock.xlsx"})


# ----------------------------------------------------------------- receiving / moving
class ReceiveIn(BaseModel):
    receipt_id: str
    po_ref: str
    sku: str
    location: str
    good_qty: float
    damaged_qty: float = 0
    serials: list[str] = []
    batch: str = ""
    expiry: datetime | None = None


@app.post("/receive")
def receive(body: ReceiveIn, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    return guard(warehouse.receive, s, actor=user, **body.model_dump())


class PutawayIn(BaseModel):
    task_ref: str
    sku: str
    qty: float
    location: str
    scanned_bin: str
    lot: str = ""


class ShelveIn(BaseModel):
    sku: str
    qty: float
    bin: str
    scan_id: str
    lot: str = ""


@app.get("/receiving")
def receiving_list(po_ref: str, user: User = Depends(current_user), s: Session = Depends(db)) -> list[dict]:
    """What an expected arrival should contain — codes, names and what to scan, never the expected quantity (blind
    receipt: shortages and overages are found by ``warehouse.receive``)."""
    from omai.models import ExpectedReceipt, Item

    out = []
    for e in s.scalars(select(ExpectedReceipt).where(ExpectedReceipt.po_ref == po_ref,
                                                     ExpectedReceipt.status.in_(["expected", "partial"]))
                       .order_by(ExpectedReceipt.sku)):
        item = s.get(Item, e.sku)
        out.append({"sku": e.sku, "name": item.name if item else "", "location": e.location_code,
                    "serials": bool(item and item.serial_tracked), "batch": bool(item and item.batch_tracked),
                    "expiry": bool(item and item.expiry_tracked)})
    return out


@app.get("/shelving/{loc}")
def shelving_list(loc: str, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    """What still has no shelf (codes and names, no quantities) and the shelves to choose from."""
    from omai.models import Bin

    return {"items": warehouse.unshelved(s, loc),
            "bins": [b.code for b in s.scalars(select(Bin).where(Bin.location_code == loc, Bin.active.is_(True))
                                               .order_by(Bin.code))]}


@app.post("/shelving/{loc}")
def shelving_scan(loc: str, body: ShelveIn, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    return guard(warehouse.shelve, s, location=loc, sku=body.sku.strip(), qty=body.qty,
                 scanned_bin=body.bin.strip().upper(), actor=user, scan_id=body.scan_id, lot=body.lot.strip())


@app.post("/putaway")
def putaway(body: PutawayIn, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    return guard(warehouse.putaway, s, actor=user, **body.model_dump())


@app.get("/slotting/{sku}/{loc}")
def slotting(sku: str, loc: str, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    return {"bin": guard(warehouse.suggest_bin, s, sku, loc)}


class ScansIn(BaseModel):
    scans: list[dict]


@app.post("/orders/{order_ref}/pick")
def pick(order_ref: str, body: ScansIn, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    return guard(warehouse.pick, s, order_ref=order_ref, scans=body.scans, actor=user)


class DispatchIn(BaseModel):
    handover: dict


@app.post("/orders/{order_ref}/dispatch")
def dispatch(order_ref: str, body: DispatchIn, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    """Handover. While critical data is stale it is blocked unless a manager allowed a manual release in the bot
    (``warehouse.grant_fallback``) — a name typed in a form is never enough."""
    try:
        return warehouse.dispatch(s, order_ref=order_ref, actor=user, handover=body.handover)
    except StockError as exc:
        if "эскирган" in str(exc):
            from omai.telegram_bot import ask_fallback

            ask_fallback(s, order_ref, user)
        s.commit()   # keep the block record and the escalation
        raise HTTPException(409, str(exc)) from exc


class ReleaseIn(BaseModel):
    approved: bool


@app.post("/orders/{order_ref}/release")
def release(order_ref: str, body: ReleaseIn, user: User = Depends(need(Role.accountant, Role.owner)),
            s: Session = Depends(db)) -> dict:
    """Release authorisation by the designated approver (CASH's role), logged in — no extra webhook secret."""
    o = guard(warehouse.set_release, s, order_ref, body.approved, f"{user.role}:{user.id}")
    return {"order_ref": o.order_ref, "release_status": o.release_status}


class TransferIn(BaseModel):
    from_loc: str
    to_loc: str
    lines: list[dict]
    assignee_id: str | None = None


@app.post("/transfers")
def transfer_create(body: TransferIn, user: User = Depends(need(Role.manager, Role.owner, Role.custodian)),
                    s: Session = Depends(db)) -> dict:
    data = body.model_dump()
    if not data.get("assignee_id"):   # the page doesn't pick a person: whoever answers for the source place
        from omai.models import Location
        from omai.routine import _lead

        loc = s.get(Location, data["from_loc"])
        lead = _lead(s, loc) if loc is not None else None
        data["assignee_id"] = lead.id if lead else None
    if not data["lines"]:
        raise HTTPException(400, "товар йўқ")
    t = guard(warehouse.create_transfer, s, **data)
    return {"id": t.id, "status": t.status}


@app.post("/transfers/{tid}/dispatch")
def transfer_out(tid: str, body: ScansIn, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    return guard(warehouse.dispatch_transfer, s, transfer_id=tid, scans=body.scans, actor=user)


@app.post("/transfers/{tid}/receive")
def transfer_in(tid: str, body: ScansIn, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    return guard(warehouse.receive_transfer, s, transfer_id=tid, scans=body.scans, actor=user)


class ReturnIn(BaseModel):
    original_doc: str
    sku: str
    qty: float
    location: str
    serial: str = ""
    kind: str = "customer"


@app.post("/returns")
def return_open(body: ReturnIn, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    rc = guard(warehouse.open_return, s, actor=user, **body.model_dump())
    from omai.telegram_bot import notify_return

    notify_return(s, rc, user)   # managers get ✅ сотувга / ❌ шикастланган in Telegram
    return {"id": rc.id, "status": rc.status}


@app.post("/returns/{rid}/{decision}")
def return_decide(rid: str, decision: str, user: User = Depends(need(Role.manager, Role.owner)),
                  s: Session = Depends(db)) -> dict:
    rc = guard(warehouse.decide_return, s, return_id=rid, accept=decision == "accept", approver=user)
    return {"id": rc.id, "status": rc.status}


# ----------------------------------------------------------------- forms for picking, transfers, returns (02.12)
def _names(s: Session, skus) -> dict:
    from omai.models import Item

    return {i.sku: i for i in s.scalars(select(Item).where(Item.sku.in_(set(skus))))} if skus else {}


@app.get("/places")
def places(user: User = Depends(current_user), s: Session = Depends(db)) -> list[dict]:
    """Where stock can be: OMAI's warehouses first, technicians, then the rest (codes and names)."""
    from omai import master

    return [{"code": loc.code, "name": loc.name, "kind": loc.kind, "omai": loc.movement_source == "omai"}
            for loc in master.warehouses(s)]


@app.get("/orders/{order_ref}/form")
def order_form(order_ref: str, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    """What to pick for an order: each line, how many are already packed, and where to take them (FIFO / FEFO)."""
    from omai.models import DispatchOrder

    o = s.scalar(select(DispatchOrder).where(DispatchOrder.order_ref == order_ref))
    if o is None:
        raise HTTPException(404, "буюртма топилмади")
    items = _names(s, [ln["sku"] for ln in o.lines])
    lines = []
    for ln in o.lines:
        it = items.get(ln["sku"])
        packed = balance(s, sku=ln["sku"], loc=o.location_code, bin_=warehouse.PACK, cond="saleable")
        lines.append({"sku": ln["sku"], "name": it.name if it else "", "qty": ln["qty"], "packed": packed,
                      "serials": bool(it and it.serial_tracked),
                      "plan": warehouse.pick_plan(s, ln["sku"], o.location_code, max(ln["qty"] - packed, 0))})
    return {"order_ref": o.order_ref, "location": o.location_code, "status": o.status,
            "release": o.release_status, "lines": lines}


@app.get("/transfers/{tid}/form")
def transfer_form(tid: str, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    """The source sees what to send and where to take it; the destination sees what to expect — codes and names,
    without quantities (a blind receipt: shortages are found by the server)."""
    from omai.models import Transfer

    t = s.get(Transfer, tid)
    if t is None:
        raise HTTPException(404, "кўчириш топилмади")
    items = _names(s, [ln["sku"] for ln in t.lines])
    receiving = t.status in ("in_transit", "partial")
    lines = []
    for ln in t.lines:
        it = items.get(ln["sku"])
        row = {"sku": ln["sku"], "name": it.name if it else "", "serials": bool(it and it.serial_tracked)}
        if not receiving:
            row["qty"] = ln.get("qty", 1)
            row["plan"] = warehouse.pick_plan(s, ln["sku"], t.from_loc, float(ln.get("qty", 1)))
        lines.append(row)
    return {"id": t.id, "from": t.from_loc, "to": t.to_loc, "status": t.status, "step": "in" if receiving else "out",
            "lines": lines}


@app.get("/returns/open")
def returns_open(user: User = Depends(need(Role.manager, Role.owner)), s: Session = Depends(db)) -> list[dict]:
    from omai.models import ReturnCase

    rows = s.scalars(select(ReturnCase).where(ReturnCase.status == "quarantine")).all()
    items = _names(s, [r.sku for r in rows])
    return [{"id": r.id, "sku": r.sku, "name": items[r.sku].name if r.sku in items else "", "lot": r.lot, "qty": r.qty,
             "location": r.location_code, "doc": r.original_doc, "kind": r.kind} for r in rows]


class TechIssueIn(BaseModel):
    sku: str
    qty: float
    from_loc: str
    from_bin: str = ""
    technician_loc: str
    days: int = 7
    serial: str = ""


@app.post("/technician/issue")
def technician_issue(body: TechIssueIn, user: User = Depends(need(Role.staff, Role.custodian, Role.manager, Role.owner)),
                     s: Session = Depends(db)) -> dict:
    """Goods given to a technician (or rented out): they leave the shelf for the technician's place, with the date
    they are expected back (a task then reminds)."""
    from datetime import timedelta
    import uuid

    if not 0 < body.days <= 90:
        raise HTTPException(400, "қайтиш муддати 1–90 кун")
    return guard(warehouse.issue_to_technician, s, sku=body.sku.strip(), qty=body.qty, from_loc=body.from_loc,
                 from_bin=body.from_bin.strip().upper(), technician_loc=body.technician_loc,
                 expected_back=now_utc() + timedelta(days=body.days), actor=user, lot=body.serial.strip(),
                 ref=uuid.uuid4().hex[:12])


# ----------------------------------------------------------------- counts
class CountIn(BaseModel):
    location: str
    counter_id: str
    checker_id: str
    deadline: datetime
    skus: list[str] | None = None
    bins: list[str] | None = None
    kind: str = "cycle"
    freeze: bool = False


@app.post("/counts")
def count_create(body: CountIn, user: User = Depends(need(Role.manager, Role.owner)), s: Session = Depends(db)) -> dict:
    c = guard(counting.create, s, location=body.location, counter=s.get(User, body.counter_id),
              checker=s.get(User, body.checker_id), deadline=body.deadline, skus=body.skus, bins=body.bins,
              kind=body.kind, freeze=body.freeze)
    return {"id": c.id, "lines": len(c.lines)}


def _count(s: Session, cid: str) -> Count:
    c = s.get(Count, cid)
    if c is None:
        raise HTTPException(404)
    return c


@app.post("/counts/{cid}/start")
def count_start(cid: str, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    c = guard(counting.start, s, _count(s, cid))
    return {"cutoff_at": c.cutoff_at.isoformat()}


@app.get("/counts/{cid}/form")
def count_form(cid: str, user: User = Depends(current_user), s: Session = Depends(db)) -> list[dict]:
    """The blind form: no expected quantities, for anyone. Opening it starts the count (records the cutoff)."""
    c = _count(s, cid)
    if c.status == "open" and user.id == c.counter_id:
        counting.start(s, c)
    from omai.models import Item

    form = counting.blind_form(c)
    names = {i.sku: i.name for i in s.scalars(select(Item).where(Item.sku.in_({f["sku"] for f in form})))}
    return [{**f, "name": names.get(f["sku"], "")} for f in form]   # names help find the goods; still no quantities


class CountEntries(BaseModel):
    entries: list[dict]


@app.post("/counts/{cid}/submit")
def count_submit(cid: str, body: CountEntries, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    return guard(counting.submit, s, _count(s, cid), user, body.entries)


@app.get("/counts/{cid}/form.xlsx")
def count_form_xlsx(cid: str, user: User = Depends(user_from_query), s: Session = Depends(db)) -> Response:
    """The blind form as Excel (line_id, bin, sku, name, lot, qty — qty empty): count on paper or in Excel, then upload
    it. No book quantity in the file."""
    c = _count(s, cid)
    if c.status == "open" and user.id == c.counter_id:
        counting.start(s, c)                           # the counter taking the form = the cutoff, like the page
    form = counting.blind_form(c)
    names = {k: v.name for k, v in _names(s, [f["sku"] for f in form]).items()}
    rows = [{"line_id": f["line_id"], "bin": f["bin"], "sku": f["sku"], "name": names.get(f["sku"], ""),
             "lot": f["lot"], "qty": None} for f in form]
    return Response(insights.excel(rows, sheet="Count"),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename=omai-count-{c.location_code}-{cid[:8]}.xlsx"})


@app.post("/counts/{cid}/import")
async def count_import(cid: str, file: UploadFile = File(...), user: User = Depends(current_user),
                       s: Session = Depends(db)) -> dict:
    """Excel count import: columns bin, sku, lot, qty (empty qty = not counted, 0 = empty)."""
    from io import BytesIO

    from openpyxl import load_workbook

    wb = load_workbook(BytesIO(await file.read()), read_only=True)
    rows = list(wb.active.iter_rows(values_only=True))
    head = [str(h or "").strip().lower() for h in rows[0]]
    entries = [{k: v for k, v in zip(head, r)} for r in rows[1:] if any(v is not None for v in r)]
    for e in entries:
        e["lot"], e["bin"] = str(e.get("lot") or ""), str(e.get("bin") or "")
        if e.get("line_id") not in (None, ""):
            e["line_id"] = int(e["line_id"])           # our own form: matched by line
        else:
            e.pop("line_id", None)
        if e.get("qty") in ("", None):
            e["qty"] = None                            # blank = not counted, 0 = counted empty
        e.pop("name", None)
    c = _count(s, cid)
    if c.status == "open" and user.id == c.counter_id:
        counting.start(s, c)
    return guard(counting.submit, s, c, user, entries)


@app.post("/counts/{cid}/evaluate")
def count_evaluate(cid: str, user: User = Depends(need(Role.checker, Role.manager, Role.owner)),
                   s: Session = Depends(db)) -> dict:
    return guard(counting.evaluate, s, _count(s, cid))


REVIEW_ROLES = (Role.checker, Role.manager, Role.accountant, Role.owner)
COUNT_STATUS_UZ = {"open": "очилган", "counting": "саналмоқда", "recount": "қайта санаш", "review": "кўриб чиқиш",
                   "closed": "ёпилган"}
LINE_STATUS_UZ = {"pending": "саналмаган", "matched": "мос", "recount": "қайта санаш керак",
                  "investigating": "фарқ тасдиқланди", "resolved": "тузатилди"}
BLIND_LINE = ("pending", "recount")   # still to be counted: nobody sees the book or the earlier answers


@app.get("/me/counts")
def my_counts(user: User = Depends(need(*REVIEW_ROLES)), s: Session = Depends(db)) -> list[dict]:
    """Counts to review: the checker's own; every open one for a manager, accountant or owner."""
    q = select(Count).where(Count.status.in_(["counting", "recount", "review"])).order_by(Count.created_at)
    if Role(user.role) == Role.checker:
        q = q.where(Count.checker_id == user.id)
    out = []
    for c in s.scalars(q):
        by = {}
        for l in c.lines:
            by[l.status] = by.get(l.status, 0) + 1
        counter = s.get(User, c.counter_id)
        out.append({"id": c.id, "location": c.location_code, "kind": c.kind, "status": c.status,
                    "status_label": COUNT_STATUS_UZ.get(c.status, c.status), "counter": counter.name if counter else "",
                    "lines": len(c.lines), "by_status": {LINE_STATUS_UZ.get(k, k): v for k, v in sorted(by.items())}})
    return out


@app.get("/counts/{cid}/review")
def count_review(cid: str, user: User = Depends(need(*REVIEW_ROLES)), s: Session = Depends(db)) -> dict:
    """The checker's view. A line still to be counted (or recounted) shows neither the book quantity nor earlier
    answers — the recount is blind too. Two agreeing counts that differ from the book show both, for the cause."""
    from omai.models import Item

    c = _count(s, cid)
    names = {i.sku: i.name for i in s.scalars(select(Item).where(Item.sku.in_({l.sku for l in c.lines})))}
    approvals_by_line = {}
    for a in s.scalars(select(Approval).where(Approval.status != "refused")):
        if a.payload.get("count_id") == c.id:
            approvals_by_line[a.payload.get("line_id")] = {"id": a.id, "status": a.status, "action": a.action}
    people = {u.id: u.name for u in s.scalars(select(User))}
    lines = []
    for l in c.lines:
        blind = l.status in BLIND_LINE
        lines.append({"id": l.id, "bin": l.bin, "sku": l.sku, "name": names.get(l.sku, ""), "lot": l.lot,
                      "status": l.status, "status_label": LINE_STATUS_UZ.get(l.status, l.status),
                      "book": None if blind else l.book_qty, "cause": l.cause, "unlisted": l.unlisted,
                      "approval": approvals_by_line.get(l.id),
                      "results": [{"round": r.round, "by": people.get(r.counter_id, r.counter_id),
                                   "qty": None if blind else r.qty, "serials": [] if blind else r.serials}
                                  for r in sorted(l.results, key=lambda r: (r.round, r.at))]})
    order = {"investigating": 0, "recount": 1, "pending": 2, "resolved": 3, "matched": 4}
    lines.sort(key=lambda x: (order.get(x["status"], 5), x["bin"], x["sku"]))
    return {"id": c.id, "location": c.location_code, "status": c.status,
            "status_label": COUNT_STATUS_UZ.get(c.status, c.status),
            "cutoff_at": c.cutoff_at.isoformat() if c.cutoff_at else None,
            "counter": people.get(c.counter_id, ""), "checker": people.get(c.checker_id, ""),
            "can_close": user.id != c.counter_id and all(l.status in ("matched", "resolved") for l in c.lines),
            "lines": lines}


class CauseIn(BaseModel):
    cause: str
    corrective_assignee: str | None = None


@app.post("/counts/{cid}/lines/{lid}/cause")
def count_cause(cid: str, lid: int, body: CauseIn, user: User = Depends(need(Role.checker, Role.manager)),
                s: Session = Depends(db)) -> dict:
    who = s.get(User, body.corrective_assignee) if body.corrective_assignee else None
    line = guard(counting.record_cause, s, _count(s, cid), lid, body.cause, who, user)
    return {"line": line.id, "status": line.status}


@app.post("/counts/{cid}/lines/{lid}/adjustment")
def count_adjust(cid: str, lid: int, user: User = Depends(need(Role.checker, Role.manager)),
                 s: Session = Depends(db)) -> dict:
    a = guard(counting.request_adjustment, s, _count(s, cid), lid, user)
    from omai.telegram_bot import notify_approvers

    notify_approvers(s, a, user)   # a card with ✅ / ❌ in Telegram to each approver who may decide it
    return {"approval": a.id, "action": a.action, "value": a.value if Role(user.role) in COST_ROLES else None}


ACTION_LABEL_UZ = {"adjustment": "қолдиққа қўшиш (ортиқча чиқди)", "write_off": "ҳисобдан чиқариш (кам чиқди)",
                   "disposal": "утилизация"}


@app.get("/approvals/open")
def approvals_open(user: User = Depends(need(*APPROVER_ROLES)), s: Session = Depends(db)) -> list[dict]:
    """Corrections waiting for a decision or to be carried out. Values only for the roles that see costs."""
    from omai.models import Item

    people = {u.id: u.name for u in s.scalars(select(User))}
    out = []
    for a in s.scalars(select(Approval).where(Approval.status.in_(["pending", "approved"]))
                       .order_by(Approval.created_at)):
        p = a.payload
        item = s.get(Item, p.get("sku")) if p.get("sku") else None
        blocked = ("сиз сўрагансиз" if a.requested_by == user.id else
                   "сиз санагансиз" if user.id in (p.get("counted_by") or []) else None)
        out.append({"id": a.id, "action": a.action, "action_label": ACTION_LABEL_UZ.get(a.action, a.action),
                    "status": a.status, "reason": a.reason, "requested_by": people.get(a.requested_by, ""),
                    "sku": p.get("sku"), "name": item.name if item else "", "loc": p.get("loc"), "bin": p.get("bin"),
                    "book": p.get("book"), "counted": p.get("counted"), "diff": p.get("diff"),
                    "value": a.value if Role(user.role) in COST_ROLES else None,
                    "can_decide": a.status == "pending" and blocked is None, "blocked": blocked,
                    "can_execute": a.status == "approved" and Role(user.role) in (Role.manager, Role.accountant,
                                                                                    Role.owner)})
    return out


class DecideIn(BaseModel):
    approve: bool
    note: str = ""


@app.post("/approvals/{aid}/decide")
def approval_decide(aid: str, body: DecideIn, user: User = Depends(need(*APPROVER_ROLES)),
                    s: Session = Depends(db)) -> dict:
    a = s.get(Approval, aid)
    if a is None:
        raise HTTPException(404)
    return {"status": guard(approvals.decide, s, a, user, body.approve, body.note).status}


@app.post("/approvals/{aid}/execute")
def approval_execute(aid: str, user: User = Depends(need(Role.manager, Role.accountant, Role.owner)),
                     s: Session = Depends(db)) -> dict:
    a = s.get(Approval, aid)
    c = _count(s, a.payload["count_id"])
    return guard(counting.apply_adjustment, s, c, a, user, poster=None)  # IT posts the approved document in SAP and confirms


@app.post("/counts/{cid}/close")
def count_close(cid: str, user: User = Depends(need(Role.checker, Role.manager, Role.owner)),
                s: Session = Depends(db)) -> dict:
    return {"status": guard(counting.close, s, _count(s, cid), user).status}


# ----------------------------------------------------------------- dashboard
@app.get("/dashboard")
def dashboard(user: User = Depends(need(Role.manager, Role.accountant, Role.owner, Role.it)),
              s: Session = Depends(db)) -> dict:
    ex_q = select(Exception_).where(Exception_.status == "open")
    ex_total = s.scalar(select(func.count()).select_from(ex_q.subquery()))
    ex = s.scalars(ex_q.order_by(Exception_.created_at.desc()).limit(200)).all()   # the newest 200; the total shown
    states = [st.value for st in OPEN_TASK_STATES] + ["submitted"]
    due = s.scalars(select(Task).where(Task.state.in_(states)).order_by(Task.deadline)).all()
    show_cost = Role(user.role) in COST_ROLES
    return {
        "measures": insights.measures(s, user),
        "sources": freshness(s),
        "exceptions_total": ex_total,
        "exceptions": [{"id": e.id, "kind": e.kind, "kind_label": KIND_UZ.get(e.kind, e.kind), "severity": e.severity, "detail": e.detail, "ref": e.ref,
                        "owner_decision": e.owner_decision, "created_at": e.created_at.isoformat()} for e in ex],
        "tasks": [task_json(t) for t in due],
        "ageing": [r if show_cost else {k: v for k, v in r.items() if k != "value"} for r in insights.ageing(s)],
        "approvals": [{"id": a.id, "action": a.action, "reason": a.reason, "requested_by": a.requested_by,
                       "value": a.value if show_cost else None, "status": a.status}
                      for a in s.scalars(select(Approval).where(Approval.status == "pending"))],
    }


# ----------------------------------------------------------------- integrations
def _sap_secret_ok(given: str) -> bool:
    secret = settings.sap_push_webhook_secret.get_secret_value()
    return bool(secret) and hmac.compare_digest(given, secret)


@app.post("/sap/data/{kind}")
async def sap_data(kind: str, request: Request, x_omai_secret: str = Header(default=""),
                   s: Session = Depends(db)) -> dict:
    """The SAP gateway push (``push-ar-aging.ps1`` → ``$OmaiHost``): one tool's ``{"rows", "complete"}``."""
    from omai.connectors.sap_b1 import SapError, ingest_kind

    if not _sap_secret_ok(x_omai_secret):
        raise HTTPException(403)
    try:
        return {"ok": True, **ingest_kind(s, kind, await request.json())}
    except SapError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/sap/push")
async def sap_push(request: Request, x_omai_secret: str = Header(default=""), s: Session = Depends(db)) -> dict:
    from omai.connectors.sap_b1 import SapError, ingest_payload

    if not _sap_secret_ok(x_omai_secret):
        raise HTTPException(403)
    try:
        return ingest_payload(s, await request.json())
    except SapError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/telegram/webhook/{secret}")
async def telegram_webhook(secret: str, request: Request, background: BackgroundTasks,
                           s: Session = Depends(db)) -> dict[str, Any]:
    """Buttons and messages from OMAI's bot. A question in words is answered right after this reply (in the background),
    so Telegram never waits on the AI."""
    expected = settings.derived_secret("telegram")
    if not settings.telegram_configured or not expected or not hmac.compare_digest(secret, expected):
        raise HTTPException(403)
    from omai.notify import deliver_outbox
    from omai.telegram_bot import answer_in_background, handle_update

    upd = await request.json()
    question = handle_update(s, upd)
    s.commit()
    deliver_outbox(s)   # reply now, not at the next 5-minute tick
    if question is not None:
        background.add_task(answer_in_background, question)
    cq = upd.get("callback_query")
    if cq:   # stop the button's spinner (a method returned in the webhook answer)
        return {"method": "answerCallbackQuery", "callback_query_id": cq["id"]}
    return {"ok": True}
