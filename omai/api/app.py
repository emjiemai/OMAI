"""OMAI HTTP API: staff workspace, owner dashboard, webhooks (CASH release, SAP gateway push, Telegram)."""

from __future__ import annotations

import hmac
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from omai.ledger import KIND_UZ
from omai import approvals, auth, counting, insights, tasks, warehouse
from omai.config import settings
from omai.db import SessionLocal, init_db
from omai.ledger import StockError, available, balance
from omai.models import (APPROVER_ROLES, COST_ROLES, OPEN_TASK_STATES, ROLE_UZ, Approval, Count, Exception_,
                         Role, Task, User, now_utc)
from omai.sources import freshness

STATIC = Path(__file__).parent / "static"
app = FastAPI(title="OMAI Virtual Warehouse Manager", version="0.1.0")


@app.on_event("startup")
def _startup() -> None:
    init_db()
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


@app.get("/admin")
def admin_page() -> FileResponse:
    return FileResponse(STATIC / "admin.html")


@app.get("/health")
def health(s: Session = Depends(db)) -> dict:
    return {"ok": True, "sources": freshness(s), "at": now_utc().isoformat()}


# ----------------------------------------------------------------- auth
class LoginIn(BaseModel):
    login: str
    pin: str


@app.post("/auth/login")
def login(body: LoginIn, s: Session = Depends(db)) -> dict:
    user = s.scalar(select(User).where(User.login == body.login, User.active.is_(True)))
    if user is None or not auth.check_pin(body.pin, user.pin_hash):
        raise HTTPException(401, "логин ёки PIN нотўғри")
    return {"token": auth.issue(user.id), "user": {"id": user.id, "name": user.name, "role": user.role}}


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


@app.get("/reports/stock.xlsx")
def stock_xlsx(user: User = Depends(current_user), s: Session = Depends(db)) -> Response:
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
    manual_override_by: str | None = None


@app.post("/orders/{order_ref}/dispatch")
def dispatch(order_ref: str, body: DispatchIn, user: User = Depends(current_user), s: Session = Depends(db)) -> dict:
    override = s.get(User, body.manual_override_by) if body.manual_override_by else None
    try:
        return warehouse.dispatch(s, order_ref=order_ref, actor=user, handover=body.handover,
                                  manual_override_by=override)
    except StockError as exc:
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
    t = guard(warehouse.create_transfer, s, **body.model_dump())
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
    return {"id": rc.id, "status": rc.status}


@app.post("/returns/{rid}/{decision}")
def return_decide(rid: str, decision: str, user: User = Depends(need(Role.manager, Role.owner)),
                  s: Session = Depends(db)) -> dict:
    rc = guard(warehouse.decide_return, s, return_id=rid, accept=decision == "accept", approver=user)
    return {"id": rc.id, "status": rc.status}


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
        e["lot"] = str(e.get("lot") or "")
    return guard(counting.submit, s, _count(s, cid), user, entries)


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
    from omai.notify import tell

    for u in s.scalars(select(User).where(User.role.in_([r.value for r in APPROVER_ROLES]), User.active.is_(True),
                                          User.id != user.id)):
        tell(s, u, f"✍️ Тасдиқлаш керак: санашдаги фарқ, {a.payload['sku']} ({a.payload['loc']}). "
                   f"Иш саҳифасида кўринг: {settings.public_url}/", dedupe_key=f"approval:{a.id}:{u.id}")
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
    ex = s.scalars(select(Exception_).where(Exception_.status == "open").order_by(Exception_.created_at.desc())).all()
    states = [st.value for st in OPEN_TASK_STATES] + ["submitted"]
    due = s.scalars(select(Task).where(Task.state.in_(states)).order_by(Task.deadline)).all()
    show_cost = Role(user.role) in COST_ROLES
    return {
        "measures": insights.measures(s, user),
        "sources": freshness(s),
        "exceptions": [{"id": e.id, "kind": e.kind, "kind_label": KIND_UZ.get(e.kind, e.kind), "severity": e.severity, "detail": e.detail, "ref": e.ref,
                        "owner_decision": e.owner_decision, "created_at": e.created_at.isoformat()} for e in ex],
        "tasks": [task_json(t) for t in due],
        "ageing": [r if show_cost else {k: v for k, v in r.items() if k != "value"} for r in insights.ageing(s)],
        "approvals": [{"id": a.id, "action": a.action, "reason": a.reason, "requested_by": a.requested_by,
                       "value": a.value if show_cost else None, "status": a.status}
                      for a in s.scalars(select(Approval).where(Approval.status == "pending"))],
    }


# ----------------------------------------------------------------- admin: people and access
# The owner and IT manage who may use OMAI (web and Telegram). Only the owner gives or changes the roles that approve
# or see costs (manager, accountant, owner). Nobody blocks or demotes themselves; one active owner always stays.
ADMIN_ROLES = (Role.owner, Role.it)


def _user_json(u: User) -> dict:
    return {"id": u.id, "name": u.name, "login": u.login, "role": u.role, "role_label": ROLE_UZ.get(u.role, u.role),
            "location": u.location_code, "manager_id": u.manager_id, "active": u.active, "on_call": u.on_call,
            "telegram": bool(u.telegram_chat_id), "has_pin": bool(u.pin_hash),
            "shift": f"{u.shift_start:%H:%M}–{u.shift_end:%H:%M}", "workdays": u.workdays}


def _check_pin(pin: str) -> None:
    if not (pin.isdigit() and 4 <= len(pin) <= 12):
        raise HTTPException(400, "PIN 4–12 та рақам бўлсин")


def _may_manage(actor: User, role: str) -> None:
    if Role(actor.role) != Role.owner and Role(role) in APPROVER_ROLES:
        raise HTTPException(403, "бу лавозимни фақат раҳбар бера олади")


def _owners_left(s: Session, without: str) -> int:
    return len(s.scalars(select(User).where(User.role == Role.owner.value, User.active.is_(True),
                                            User.id != without)).all())


@app.get("/admin/users")
def admin_users(user: User = Depends(need(*ADMIN_ROLES)), s: Session = Depends(db)) -> dict:
    from omai.models import Location

    return {"me": user.id, "users": [_user_json(u) for u in s.scalars(select(User).order_by(User.active.desc(), User.name))],
            "roles": [{"value": r.value, "label": ROLE_UZ[r.value]} for r in Role],
            "locations": [{"code": loc.code, "name": loc.name} for loc in
                          s.scalars(select(Location).where(Location.active.is_(True)).order_by(Location.code))]}


class NewUserIn(BaseModel):
    login: str
    name: str
    role: str
    pin: str
    location: str | None = None
    manager_id: str | None = None


@app.post("/admin/users")
def admin_add_user(body: NewUserIn, user: User = Depends(need(*ADMIN_ROLES)), s: Session = Depends(db)) -> dict:
    from omai.ledger import audit

    login_ = body.login.strip().lower()
    if not login_.replace("_", "").replace(".", "").isalnum() or len(login_) > 32:
        raise HTTPException(400, "логин: лотин ҳарфлари ва рақамлар, 32 тагача")
    if body.role not in {r.value for r in Role}:
        raise HTTPException(400, "лавозим нотўғри")
    _may_manage(user, body.role)
    _check_pin(body.pin)
    if s.get(User, login_) or s.scalar(select(User).where(User.login == login_)):
        raise HTTPException(409, "бундай логин бор")
    u = User(id=login_, login=login_, name=body.name.strip()[:120] or login_, role=body.role,
             pin_hash=auth.hash_pin(body.pin), location_code=body.location or None, manager_id=body.manager_id or None)
    s.add(u)
    audit(s, user.id, "user_added", u.id, role=u.role)
    s.flush()
    return _user_json(u)


class UserChangeIn(BaseModel):
    name: str | None = None
    role: str | None = None
    location: str | None = None
    manager_id: str | None = None
    active: bool | None = None
    on_call: bool | None = None
    pin: str | None = None
    telegram_off: bool = False


@app.patch("/admin/users/{uid}")
def admin_change_user(uid: str, body: UserChangeIn, user: User = Depends(need(*ADMIN_ROLES)),
                      s: Session = Depends(db)) -> dict:
    from omai.ledger import audit

    u = s.get(User, uid)
    if u is None:
        raise HTTPException(404)
    _may_manage(user, u.role)                       # IT can't touch a manager / accountant / owner
    changed: list[str] = []
    if body.role is not None and body.role != u.role:
        if body.role not in {r.value for r in Role}:
            raise HTTPException(400, "лавозим нотўғри")
        if u.id == user.id:
            raise HTTPException(400, "ўз лавозимингизни ўзгартира олмайсиз")
        _may_manage(user, body.role)
        if u.role == Role.owner.value and not _owners_left(s, u.id):
            raise HTTPException(400, "камида битта раҳбар қолиши керак")
        u.role = body.role
        changed.append("role")
    if body.active is not None and body.active != u.active:
        if not body.active and u.id == user.id:
            raise HTTPException(400, "ўзингизни блоклай олмайсиз")
        if not body.active and u.role == Role.owner.value and not _owners_left(s, u.id):
            raise HTTPException(400, "камида битта раҳбар қолиши керак")
        u.active = body.active
        if not body.active:
            u.telegram_chat_id = None               # blocked: no more messages, the bot forgets the chat
        changed.append("active")
    if body.telegram_off and u.telegram_chat_id:
        u.telegram_chat_id = None
        changed.append("telegram")
    if body.pin is not None:
        _check_pin(body.pin)
        u.pin_hash = auth.hash_pin(body.pin)
        changed.append("pin")
    for field, attr in (("name", "name"), ("location", "location_code"), ("manager_id", "manager_id"),
                        ("on_call", "on_call")):
        value = getattr(body, field)
        if isinstance(value, str):
            value = value.strip()[:120] or None
            if value is None and field == "name":
                continue                            # a name can't be empty
        if (value is not None or field in ("location", "manager_id")) and getattr(body, field) is not None \
                and value != getattr(u, attr):
            setattr(u, attr, value)
            changed.append(field)
    if changed:
        audit(s, user.id, "user_changed", u.id, fields=changed)   # what changed, never the PIN
    return _user_json(u)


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
async def telegram_webhook(secret: str, request: Request, s: Session = Depends(db)) -> dict[str, Any]:
    """Task buttons: ``t:<task id>:<start|help|problem|submit>``. Submit from Telegram only opens the workspace
    link — evidence (scans) is entered there."""
    expected = settings.derived_secret("telegram")
    if not settings.telegram_configured or not expected or not hmac.compare_digest(secret, expected):
        raise HTTPException(403)
    from omai.notify import deliver_outbox
    from omai.telegram_bot import handle_update

    upd = await request.json()
    handle_update(s, upd)
    deliver_outbox(s)   # reply now, not at the next 5-minute tick
    cq = upd.get("callback_query")
    if cq:   # stop the button's spinner (a method returned in the webhook answer)
        return {"method": "answerCallbackQuery", "callback_query_id": cq["id"]}
    return {"ok": True}
