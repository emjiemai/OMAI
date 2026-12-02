"""OMAI's own Telegram bot — the way people use OMAI, like the company's OPS Manager Bot (02.12.2026).

* **Who:** people come from mgmg-agents (``omai/people.py``): registered in OPS Manager Bot, given an OMAI role on the
  Admin Bot's /xodimlar card. The bot knows them by their Telegram account — no /login, no PIN. Someone without a role
  is told how to get one (and their Telegram id, for the admin).
* **Buttons under the message box** by role; **words** for anything else (``omai/agent.py``: the AI only picks the
  action, the code computes every number).
* **Manager steps are taps, not shell commands:** switch a warehouse to OMAI, start a count (warehouse → who counts →
  who checks → deadline), add shelves, start shelving, decide corrections, release orders, accept finished tasks.
* **Forms** (blind count, receiving, shelving, the checker's review) open inside Telegram as a Mini App
  (``omai/webapp.py``); the menu button «OMAI» opens the work page too.

In production the API's webhook calls ``handle_update`` (a question in words is answered right after, in the
background); ``python -m omai.telegram_bot`` polls Telegram with a TEST bot for trying things on a laptop.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from omai import agent, answers, approvals, master, people, tasks, warehouse
from omai.config import settings
from omai.db import init_db, session_scope
from omai.ledger import StockError, audit, raise_exception
from omai.models import (APPROVER_ROLES, COST_ROLES, OPEN_TASK_STATES, ROLE_UZ, Approval, BotState, Count,
                         DispatchOrder, Exception_, Item, Location, Role, Task, User, now_utc)
from omai.notify import deliver_outbox, queue, task_buttons, tell, webapp_button

B_TASKS, B_WORK, B_COUNTS, B_APPROVE = "📋 Топшириқларим", "🧾 Иш саҳифаси", "📦 Санашлар", "✍️ Тасдиқлаш"
B_RELEASE, B_WH, B_STATUS, B_PEOPLE, B_HELP = "🚚 Чиқариш", "🏬 Омборлар", "📊 Ҳолат", "👥 Уланганлар", "❓ Ёрдам"
KEYBOARDS: dict[str, list[list[str]]] = {
    "staff": [[B_TASKS, B_WORK], [B_HELP]],
    "custodian": [[B_TASKS, B_WORK], [B_HELP]],
    "checker": [[B_TASKS, B_COUNTS], [B_WORK, B_HELP]],
    "manager": [[B_TASKS, B_COUNTS], [B_APPROVE, B_WH], [B_STATUS, B_WORK], [B_PEOPLE, B_HELP]],
    "owner": [[B_TASKS, B_COUNTS], [B_APPROVE, B_RELEASE], [B_WH, B_STATUS], [B_WORK, B_PEOPLE], [B_HELP]],
    "accountant": [[B_APPROVE, B_RELEASE], [B_STATUS, B_WORK], [B_HELP]],
    "it": [[B_STATUS, B_PEOPLE], [B_HELP]],
}
ALL_BUTTONS = {b for rows in KEYBOARDS.values() for row in rows for b in row}
LEADS = {Role.manager, Role.owner}
COUNT_VIEW = {Role.checker, Role.manager, Role.accountant, Role.owner}
RELEASERS = {Role.accountant, Role.owner}
STATUS_ROLES = {Role.manager, Role.accountant, Role.owner, Role.it}
SOURCE_UZ = {"sap": "SAP", "1c": "1С", "billz": "Billz"}
COUNT_STATUS_UZ = {"open": "очилган", "counting": "саналмоқда", "recount": "қайта санаш", "review": "кўриб чиқиш",
                   "closed": "ёпилган"}
ACTION_LABEL_UZ = {"adjustment": "қолдиққа қўшиш (ортиқча чиқди)", "write_off": "ҳисобдан чиқариш (кам чиқди)",
                   "disposal": "утилизация"}
NOTE_MINUTES = 15
_seen: deque[int] = deque(maxlen=2000)   # Telegram resends an update it thinks failed: answer it once


@dataclass
class Question:
    """A message in words, answered after the webhook has replied (the AI may take a few seconds)."""
    chat: str
    telegram_id: int
    text: str


# ----------------------------------------------------------------- sending
def _reply(s: Session, chat: str, text: str, buttons: list | None = None, keyboard: list | None = None,
           edit: int | None = None, remove_keyboard: bool = False) -> None:
    body: dict = {"text": text, "buttons": buttons or []}
    if keyboard:
        body["keyboard"] = [[{"text": t} for t in row] for row in keyboard]
    if edit:
        body["edit_message_id"] = edit
    if remove_keyboard:
        body["remove_keyboard"] = True
    queue(s, "telegram", chat, body)


def _keyboard(user: User) -> list[list[str]]:
    return KEYBOARDS.get(user.role, [[B_HELP]])


def _role(user: User) -> Role:
    return Role(user.role)


# ----------------------------------------------------------------- texts
def _help(user: User) -> str:
    r = _role(user)
    lines = [f"{escape(people.polite(user))}, мен OMAI — омбор ёрдамчисиман. Ролингиз: {escape(people.label(user))}.", ""]
    if r != Role.it:
        lines += [f"{B_TASKS} — очиқ топшириқларингиз: ▶ Бошлаш, 🆘 Ёрдам, ⚠ Муаммо, ✅ Топшириш.",
                  f"{B_WORK} — санаш, қабул қилиш ва жойлаш формалари (Telegram ичида очилади)."]
    if r in COUNT_VIEW:
        lines.append(f"{B_COUNTS} — санашлар ҳолати" + (" ва янги санаш бошлаш." if r in LEADS else "."))
    if r in APPROVER_ROLES:
        lines.append(f"{B_APPROVE} — тасдиқ кутаётган тузатишлар.")
    if r in RELEASERS:
        lines.append(f"{B_RELEASE} — чиқаришга рухсат кутаётган буюртмалар.")
    if r in LEADS:
        lines.append(f"{B_WH} — омборлар: OMAI'га ўтказиш, жавонлар, жойлаштириш.")
    if r in STATUS_ROLES:
        lines.append(f"{B_STATUS} — SAP, 1С, Billz янгилиги ва очиқ муаммолар.")
    lines += ["", "Саволингизни ўзингиз ёзсангиз ҳам бўлади, масалан: «010-02810-10 нечта бор?», «Fenix 8 қаерда?»"
              + (", «санаш қандай кетяпти?»" if r in COUNT_VIEW else "") + "."]
    return "\n".join(lines)


def status_text(s: Session) -> str:
    """Counts and freshness only — no quantities, no money (IT sees no company figures)."""
    from omai.insights import BILLZ_SHOP_SAP_WAREHOUSES
    from omai.sources import freshness

    out = ["📊 <b>OMAI ҳолати</b>", "", "<b>Манбалар</b>"]
    for src in freshness(s):
        name = SOURCE_UZ.get(src["source"], src["source"])
        if src["last_success"] is None:
            out.append(f"⚪ {name} — уланмаган")
        else:
            age = src["age_minutes"]
            when = f"{age:.0f} дақ. олдин" if age < 120 else f"{age / 60:.0f} соат олдин" if age < 2880 else \
                f"{age / 1440:.0f} кун олдин"
            out.append(f"{'🔴' if src['stale'] else '✅'} {name} — {when}" + (" (эскирган)" if src["stale"] else ""))
    mism = s.scalars(select(Exception_).where(Exception_.kind == "system_mismatch", Exception_.status == "open")).all()
    by = {k: sum(1 for e in mism if (e.ref or "").startswith(k + ":")) for k in SOURCE_UZ}
    out += ["", "<b>Тизимлар фарқи</b> (очиқ, товар × омбор)"] + [f"• {name}: {by[k]} та" for k, name in SOURCE_UZ.items()]
    shop = s.scalar(select(Location).where(Location.billz_shop_id.is_not(None)))
    if shop is not None:
        out.append(f"Billz дўкони {shop.code} SAP'нинг {', '.join(BILLZ_SHOP_SAP_WAREHOUSES.get(shop.code, (shop.code,)))} "
                   "омборлари йиғиндиси билан солиштирилади.")
    other = s.scalar(select(func.count()).select_from(Exception_).where(Exception_.status == "open",
                                                                         Exception_.kind != "system_mismatch"))
    states = [st.value for st in OPEN_TASK_STATES]
    overdue = sum(1 for t in s.scalars(select(Task).where(Task.state.in_(states))) if tasks.is_overdue(t))
    pilot = [loc.code for loc in master.run_by_omai(s)]
    users = s.scalar(select(func.count()).select_from(User).where(User.active.is_(True)))
    out += ["", f"Бошқа очиқ муаммолар: {other} та", f"Муддати ўтган топшириқлар: {overdue} та",
            f"OMAI юритаётган омборлар: {', '.join(pilot) or 'ҳали йўқ'}", f"Уланганлар: {users} киши"]
    return "\n".join(out)


def people_text(s: Session) -> str:
    rows = s.scalars(select(User).where(User.active.is_(True)).order_by(User.role, User.name)).all()
    if not rows:
        return "Ҳали ҳеч ким уланмаган. Admin Bot'да /xodimlar → ходим → 🏬 OMAI орқали роль беринг."
    out = ["👥 <b>OMAI'га уланганлар</b>"]
    for code, label in ROLE_UZ.items():
        group = [u for u in rows if u.role == code]
        if group:
            out.append(f"<b>{label}</b>: " + ", ".join(escape(u.name) + (f" ({escape(u.location_code)})"
                                                                         if u.location_code else "") for u in group))
    out += ["", "Роль Admin Bot'да берилади: /xodimlar → ходим → 🏬 OMAI. Ботни ҳар ким бир марта очиб /start юбориши "
            "керак — шундан кейин топшириқлар келади."]
    return "\n".join(out)


# ----------------------------------------------------------------- views
def _tasks(s: Session, chat: str, user: User) -> None:
    states = [st.value for st in OPEN_TASK_STATES]
    mine = s.scalars(select(Task).where(Task.assignee_id == user.id, Task.state.in_(states))
                     .order_by(Task.priority, Task.deadline)).all()
    for t in mine[:10]:
        due = t.deadline.astimezone(settings.tz).strftime("%H:%M %d.%m")
        _reply(s, chat, f"<b>{escape(t.title)}</b>\nМуддат {due} · {tasks.STATE_UZ.get(t.state, t.state)}"
                        f"{' · ⚠ муддати ўтган' if tasks.is_overdue(t) else ''}"
                        + (f"\n{escape(t.result_required)}" if t.result_required else ""), task_buttons(t.id, t.kind))
    waiting = []
    if _role(user) in LEADS | {Role.checker}:
        waiting = [t for t in s.scalars(select(Task).where(Task.state == "submitted").order_by(Task.updated_at))
                   if t.assignee_id != user.id and (t.accepting_role == user.role or _role(user) in LEADS)]
        for t in waiting[:10]:
            who = s.get(User, t.assignee_id) if t.assignee_id else None
            _reply(s, chat, f"✋ <b>Қабул кутмоқда</b>: {escape(t.title)}\nТопширди: {escape(who.name if who else '—')}",
                   [[{"text": "✅ Қабул", "callback_data": f"t:{t.id}:accept"},
                     {"text": "↩ Қайтариш", "callback_data": f"t:{t.id}:reopen"}]])
    if not mine and not waiting:
        _reply(s, chat, "Очиқ топшириқ йўқ. Раҳмат.", keyboard=_keyboard(user))


def _workspace(s: Session, chat: str, user: User) -> None:
    buttons = [[webapp_button("🧾 Иш саҳифасини очиш", "/")]]
    if _role(user) in COST_ROLES | {Role.it}:
        buttons.append([webapp_button("📈 Раҳбар саҳифаси", "/owner")])
    _reply(s, chat, "Санаш, қабул қилиш, жойлаш ва тасдиқлаш формалари шу ерда очилади (пастдаги «OMAI» тугмаси ҳам "
                    "очади).", buttons)


def _counts(s: Session, chat: str, user: User, edit: int | None = None) -> None:
    rows = s.scalars(select(Count).where(Count.status.in_(master.OPEN_COUNT)).order_by(Count.created_at)).all()
    if _role(user) == Role.checker:
        rows = [c for c in rows if c.checker_id == user.id]
    out = ["📦 <b>Санашлар</b>"]
    buttons: list[list[dict]] = []
    for c in rows[:10]:
        counter, checker = s.get(User, c.counter_id), s.get(User, c.checker_id)
        left = sum(1 for line in c.lines if line.status in ("pending", "recount"))
        diff = sum(1 for line in c.lines if line.status == "investigating")
        out.append(f"• {escape(c.location_code)} · {COUNT_STATUS_UZ.get(c.status, c.status)} · {len(c.lines)} қатор, "
                   f"саналмаган {left}, фарқ {diff} · санайди: {escape(counter.name if counter else '—')}, "
                   f"текширади: {escape(checker.name if checker else '—')} · муддат "
                   f"{c.deadline.astimezone(settings.tz):%d.%m %H:%M}")
        buttons.append([webapp_button(f"🔎 {c.location_code}: кўриб чиқиш", f"/?count={c.id}")])
    if not rows:
        out.append("Очиқ санаш йўқ.")
    if _role(user) in LEADS:
        buttons.append([{"text": "➕ Санаш бошлаш", "callback_data": "cw"}])
    _reply(s, chat, "\n".join(out), buttons, edit=edit)


def approval_card(s: Session, a: Approval, viewer: User) -> tuple[str, list[list[dict]]]:
    p = a.payload
    item = s.get(Item, p.get("sku")) if p.get("sku") else None
    who = s.get(User, a.requested_by)
    status = {"pending": "тасдиқ кутилмоқда", "approved": "тасдиқланди — бажариш кутилмоқда", "refused": "рад этилди",
              "executed": "бажарилди"}.get(a.status, a.status)
    diff = p.get("diff")
    lines = [f"✍️ <b>{ACTION_LABEL_UZ.get(a.action, a.action)}</b>",
             f"{escape(str(p.get('sku') or ''))} {escape(item.name if item else '')}",
             f"{escape(str(p.get('loc') or ''))}{(' / ' + escape(str(p.get('bin')))) if p.get('bin') else ''} · ҳисобда "
             f"{p.get('book')} → саналди {p.get('counted')}"
             + (f" (фарқ {'+' if diff and diff > 0 else ''}{diff})" if diff is not None else ""),
             f"Сабаб: {escape(a.reason or '—')}", f"Сўради: {escape(who.name if who else '—')} · {status}"]
    if _role(viewer) in COST_ROLES and a.value:
        lines.insert(3, f"Қиймати: {a.value:,.0f}".replace(",", " "))
    buttons: list[list[dict]] = []
    blocked = a.requested_by == viewer.id or viewer.id in (p.get("counted_by") or [])
    if a.status == "pending" and _role(viewer) in APPROVER_ROLES:
        if blocked:
            lines.append("<i>Сиз буни тасдиқлай олмайсиз (ўзингиз сўрагансиз ёки санашда қатнашгансиз).</i>")
        else:
            buttons.append([{"text": "✅ Тасдиқлаш", "callback_data": f"ap:{a.id}:ok"},
                            {"text": "❌ Рад этиш", "callback_data": f"ap:{a.id}:no"}])
    if a.status == "approved" and _role(viewer) in APPROVER_ROLES:
        buttons.append([{"text": "▶ Бажариш: OMAI қолдиғини тузатиш", "callback_data": f"ap:{a.id}:ex"}])
    return "\n".join(lines), buttons


def _approvals(s: Session, chat: str, user: User) -> None:
    rows = s.scalars(select(Approval).where(Approval.status.in_(["pending", "approved"])).order_by(Approval.created_at)).all()
    if not rows:
        return _reply(s, chat, "Тасдиқ кутаётган тузатиш йўқ.", keyboard=_keyboard(user))
    for a in rows[:10]:
        text, buttons = approval_card(s, a, user)
        _reply(s, chat, text, buttons)
    return None


def _order_card(s: Session, o: DispatchOrder) -> tuple[str, list[list[dict]]]:
    names = {i.sku: i.name for i in s.scalars(select(Item).where(Item.sku.in_([ln["sku"] for ln in o.lines])))}
    lines = [f"🚚 <b>{escape(o.order_ref)}</b> · {escape(o.location_code)}"]
    lines += [f"• {escape(ln['sku'])} {escape(names.get(ln['sku'], ''))} — {ln['qty']:g}" for ln in o.lines[:15]]
    if len(o.lines) > 15:
        lines.append(f"…ва яна {len(o.lines) - 15} қатор")
    return "\n".join(lines), [[{"text": "✅ Чиқаришга рухсат", "callback_data": f"rl:{o.id}:ok"},
                               {"text": "❌ Рад этиш", "callback_data": f"rl:{o.id}:no"}]]


def _releases(s: Session, chat: str, user: User) -> None:
    rows = s.scalars(select(DispatchOrder).where(DispatchOrder.status == "open",
                                                 DispatchOrder.release_status == "pending")
                     .order_by(DispatchOrder.order_ref)).all()
    if not rows:
        return _reply(s, chat, "Чиқаришга рухсат кутаётган буюртма йўқ.", keyboard=_keyboard(user))
    _reply(s, chat, f"🚚 Рухсат кутаётган буюртмалар: {len(rows)} та. Рухсат берилгач, омборчига териш топшириғи "
                    "берилади (OMAI юритаётган омборларда).")
    for o in rows[:10]:
        text, buttons = _order_card(s, o)
        _reply(s, chat, text, buttons)
    return None


# ----------------------------------------------------------------- warehouses (manager / owner)
def _warehouses(s: Session, chat: str, user: User, edit: int | None = None) -> None:
    rows = master.warehouses(s)
    buttons, row = [], []
    for loc in rows:
        row.append({"text": f"{'🟢' if loc.movement_source == 'omai' else '⚪'} {loc.code}", "callback_data": f"wh:{loc.code}"})
        if len(row) == 3:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    _reply(s, chat, "🏬 <b>Омборлар</b>\n🟢 OMAI юритади (омборчилар сканерлайди) · ⚪ SAP юритади (OMAI фақат "
                    "солиштиради).\nОмборни танланг:", buttons, edit=edit)


def _warehouse_card(s: Session, chat: str, user: User, code: str, edit: int | None = None, note: str = "") -> None:
    loc = s.get(Location, code)
    if loc is None:
        return _reply(s, chat, "Омбор топилмади.", edit=edit)
    from omai.models import ExternalBalance

    sap_items = s.scalar(select(func.count()).select_from(ExternalBalance).where(
        ExternalBalance.source == "sap", ExternalBalance.location_code == code, ExternalBalance.qty > 0))
    lines = [f"🏬 <b>{escape(loc.code)} — {escape(loc.name)}</b>",
             "OMAI юритади" if loc.movement_source == "omai" else "SAP юритади (OMAI солиштиради)",
             f"SAP'да қолдиқли товарлар: {sap_items} та"]
    buttons: list[list[dict]] = []
    if loc.movement_source == "omai":
        bins = master.bins_of(s, code)
        unshelved = len(warehouse.unshelved(s, code))
        c = master.open_count(s, code)
        lines += [f"Жавонлар: {len(bins)} та" + (f" ({', '.join(bins[:8])}{'…' if len(bins) > 8 else ''})" if bins else ""),
                  f"Жавонсиз товарлар: {unshelved} та",
                  f"Санаш: {COUNT_STATUS_UZ.get(c.status, c.status) + ' (' + str(len(c.lines)) + ' қатор)' if c else 'очиқ санаш йўқ'}"]
        if c is None:
            buttons.append([{"text": "📦 Санаш бошлаш", "callback_data": f"cw:{code}"}])
        else:
            buttons.append([webapp_button("🔎 Санашни кўриш", f"/?count={c.id}")])
        buttons.append([{"text": "🗄 Жавон қўшиш", "callback_data": f"wb:{code}"}])
        if unshelved and bins and c is None:
            buttons.append([{"text": "📥 Жойлаштиришни бошлаш", "callback_data": f"ws:{code}"}])
    else:
        buttons.append([{"text": "🔄 OMAI'га ўтказиш", "callback_data": f"wp:{code}"}])
    buttons.append([{"text": "← Омборлар", "callback_data": "wl"}])
    if note:
        lines += ["", note]
    _reply(s, chat, "\n".join(lines), buttons, edit=edit)
    return None


# ----------------------------------------------------------------- the count wizard (manager / owner)
DEADLINES = [("Бугун 18:00", 0, 18), ("Эртага 12:00", 1, 12), ("Эртага 18:00", 1, 18), ("Индинга 18:00", 2, 18)]


def _deadline(n: int) -> datetime:
    label, days, hour = DEADLINES[n]
    base = datetime.now(settings.tz) + timedelta(days=days)
    return base.replace(hour=hour, minute=0, second=0, microsecond=0)


def _people_buttons(users: list[User], prefix: str) -> list[list[dict]]:
    return [[{"text": f"{u.name} · {people.label(u)}"[:60], "callback_data": f"{prefix}:{u.id}"}] for u in users[:12]]


def _count_wizard(s: Session, chat: str, user: User, parts: list[str], edit: int | None) -> None:
    """cw → cw:<loc> → cc:<loc>:<counter> → ck:<loc>:<counter>:<checker> → cd:…:<n> (created)."""
    if not parts:   # which warehouse
        locs = master.run_by_omai(s)
        if not locs:
            return _reply(s, chat, "Ҳали OMAI юритаётган омбор йўқ. Аввал 🏬 Омборлар → омбор → «OMAI'га ўтказиш».",
                          [[{"text": "🏬 Омборлар", "callback_data": "wl"}]], edit=edit)
        return _reply(s, chat, "📦 Қайси омборда санаймиз?",
                      [[{"text": f"{loc.code} — {loc.name}"[:60], "callback_data": f"cw:{loc.code}"}] for loc in locs],
                      edit=edit)
    code = parts[0]
    loc = s.get(Location, code)
    if loc is None or loc.movement_source != "omai":
        return _reply(s, chat, f"{escape(code)} OMAI юритаётган омбор эмас.", edit=edit)
    active = s.scalars(select(User).where(User.active.is_(True)).order_by(User.name)).all()
    if len(parts) == 1:   # who counts
        counters = sorted([u for u in active if u.role in (Role.staff.value, Role.custodian.value)],
                          key=lambda u: (u.location_code != code, u.name))
        if not counters:
            return _reply(s, chat, "Санайдиган омборчи йўқ. Admin Bot'да /xodimlar → ходим → 🏬 OMAI → «омборчи» беринг.",
                          edit=edit)
        return _reply(s, chat, f"📦 {escape(code)}: ким санайди?", _people_buttons(counters, f"cc:{code}"), edit=edit)
    counter = s.get(User, parts[1])
    if counter is None or not counter.active:
        return _reply(s, chat, "Санайдиган киши топилмади.", edit=edit)
    if len(parts) == 2:   # who checks
        checkers = [u for u in active if u.id != counter.id
                    and u.role in (Role.checker.value, Role.manager.value, Role.owner.value)]
        if not checkers:
            return _reply(s, chat, "Текширувчи йўқ (санаган кишидан бошқа текширувчи, менежер ёки раҳбар керак). "
                                   "Admin Bot'да /xodimlar → 🏬 OMAI орқали «текширувчи» беринг.", edit=edit)
        return _reply(s, chat, f"📦 {escape(code)}: санайди — {escape(counter.name)}. Ким текширади?",
                      _people_buttons(checkers, f"ck:{code}:{counter.id}"), edit=edit)
    checker = s.get(User, parts[2])
    if checker is None or not checker.active:
        return _reply(s, chat, "Текширувчи топилмади.", edit=edit)
    if len(parts) == 3:   # by when
        return _reply(s, chat, f"📦 {escape(code)}: санайди — {escape(counter.name)}, текширади — {escape(checker.name)}. "
                               "Муддат?",
                      [[{"text": label, "callback_data": f"cd:{code}:{counter.id}:{checker.id}:{n}"}]
                       for n, (label, _d, _h) in enumerate(DEADLINES)], edit=edit)
    try:
        n = int(parts[3])
        _deadline(n)
    except (ValueError, IndexError):
        return _reply(s, chat, "Муддат нотўғри.", edit=edit)
    try:
        c = master.start_count(s, code, counter, checker, _deadline(n), user)
    except master.MasterError as exc:
        return _reply(s, chat, f"⚠ {escape(str(exc))}", edit=edit)
    kind = {"baseline": "бошланғич (бутун омбор, товар бўйича)", "cycle": "даврий", "full": "тўлиқ"}.get(c.kind, c.kind)
    _reply(s, chat, f"✅ Санаш бошланди: {escape(code)}, {kind}, {len(c.lines)} қатор.\nСанайди — {escape(counter.name)} "
                    f"(топшириқ юборилди), текширади — {escape(checker.name)}. Муддат {_deadline(n):%d.%m %H:%M}.\n"
                    "Санаш формасида кутилган миқдор кўрсатилмайди.", edit=edit)
    return None


# ----------------------------------------------------------------- incoming
def handle_update(s: Session, upd: dict) -> Question | None:
    """One Telegram update. Returns a ``Question`` when a message in words should be answered next (in the
    background on the server, at once in the polling loop)."""
    uid = upd.get("update_id")
    if isinstance(uid, int):
        if uid in _seen:
            return None
        _seen.append(uid)
    if "callback_query" in upd:
        _callback(s, upd["callback_query"])
        return None
    msg = upd.get("message") or {}
    chat_obj = msg.get("chat") or {}
    if chat_obj.get("type", "private") != "private":
        return None                                   # OMAI works in private chats only
    text = (msg.get("text") or "").strip()
    chat = str(chat_obj.get("id") or "")
    sender = (msg.get("from") or {}).get("id")
    if not chat or not sender:
        return None
    user = people.by_telegram(s, sender)
    if user is None:
        _reply(s, chat, "Ассалому алайкум! Бу OMAI — компаниянинг омбор ёрдамчиси.\nСиз ҳали OMAI'га уланмагансиз: "
                        "аввал OPS Manager ботида рўйхатдан ўтинг, кейин IT Admin Bot'да сизга омбор ролини беради "
                        f"(/xodimlar → 🏬 OMAI).\nСизнинг Telegram ID: <code>{sender}</code>", remove_keyboard=True)
        return None
    if not text:
        _reply(s, chat, "Ҳозирча матн ёзинг ёки пастдаги тугмалардан фойдаланинг (расм ва файллар иш саҳифасида).",
               keyboard=_keyboard(user))
        return None
    cmd = text.split()[0].split("@", 1)[0].lower()
    state = s.get(BotState, chat)
    if state and _aware(state.expires_at) < now_utc():
        s.delete(state)
        state = None
    buttons = {b for row in _keyboard(user) for b in row}
    if state and text not in buttons and not cmd.startswith("/"):
        _pending(s, chat, user, state, text)
        return None
    if state:
        s.delete(state)                               # a button or a command cancels what the bot waited for
    if cmd in ("/start", "/help") or text == B_HELP:
        _reply(s, chat, _help(user), keyboard=_keyboard(user))
    elif cmd == "/tasks" or text == B_TASKS:
        _tasks(s, chat, user)
    elif text == B_WORK:
        _workspace(s, chat, user)
    elif text == B_COUNTS and _role(user) in COUNT_VIEW:
        _counts(s, chat, user)
    elif text == B_APPROVE and _role(user) in APPROVER_ROLES:
        _approvals(s, chat, user)
    elif text == B_RELEASE and _role(user) in RELEASERS:
        _releases(s, chat, user)
    elif text == B_WH and _role(user) in LEADS:
        _warehouses(s, chat, user)
    elif (cmd == "/status" or text == B_STATUS) and _role(user) in STATUS_ROLES:
        _reply(s, chat, status_text(s), keyboard=_keyboard(user))
    elif text == B_PEOPLE and _role(user) in LEADS | {Role.it}:
        _reply(s, chat, people_text(s), keyboard=_keyboard(user))
    elif text in ALL_BUTTONS or cmd.startswith("/"):
        _reply(s, chat, "Бу сизнинг ролингиз учун эмас.", keyboard=_keyboard(user))
    else:
        return Question(chat=chat, telegram_id=int(sender), text=text[:1000])
    return None


def answer(s: Session, user: User, chat: str, text: str) -> str:
    """A message in words: the AI (or keywords) picks one of this person's actions; the code does it."""
    action, args, how = agent.route(text, user.role)
    audit(s, user.id, "bot_question", None, picked=action, how=how)   # what was done, never the text
    r = _role(user)
    if action == "help":
        _reply(s, chat, _help(user), keyboard=_keyboard(user))
    elif action == "my_tasks":
        _tasks(s, chat, user)
    elif action == "workspace":
        _workspace(s, chat, user)
    elif action == "stock":
        query = (args.get("query") or "").strip()
        if not query:
            _reply(s, chat, "Қайси товар? Артикулини ёки номини ёзинг, масалан: «010-02810-10 нечта бор?»")
        else:
            loc = (args.get("location") or "").strip().upper() or None
            _reply(s, chat, answers.stock_text(s, user, query, loc if loc and s.get(Location, loc) else None),
                   keyboard=_keyboard(user))
    elif action == "counts" and r in COUNT_VIEW:
        _counts(s, chat, user)
    elif action == "start_count" and r in LEADS:
        loc = (args.get("location") or "").strip().upper()
        _count_wizard(s, chat, user, [loc] if loc and s.get(Location, loc) else [], None)
    elif action == "approvals" and r in APPROVER_ROLES:
        _approvals(s, chat, user)
    elif action == "releases" and r in RELEASERS:
        _releases(s, chat, user)
    elif action == "warehouses" and r in LEADS:
        _warehouses(s, chat, user)
    elif action == "status" and r in STATUS_ROLES:
        _reply(s, chat, status_text(s), keyboard=_keyboard(user))
    elif action == "people" and r in LEADS | {Role.it}:
        _reply(s, chat, people_text(s), keyboard=_keyboard(user))
    else:
        examples = "«010-02810-10 нечта бор?», «менинг топшириқларим»" + (", «санаш бошла»" if r in LEADS else "")
        _reply(s, chat, f"Тушунмадим. Пастдаги тугмалардан фойдаланинг ёки шундай ёзинг: {examples}.",
               keyboard=_keyboard(user))
        action = "unknown"
    return action


def answer_in_background(q: Question) -> None:
    """The webhook's background step: answer, then send."""
    try:
        with session_scope() as s:
            user = people.by_telegram(s, q.telegram_id, lookup=False)
            if user is not None:
                answer(s, user, q.chat, q.text)
            deliver_outbox(s)
    except Exception as exc:  # noqa: BLE001 — a failed answer must not crash the worker; logged by class only
        print(f"bot answer failed: {type(exc).__name__}", flush=True)


def _pending(s: Session, chat: str, user: User, state: BotState, text: str) -> None:
    """The text the bot asked for: shelf names, or a note for «Ёрдам» / «Муаммо»."""
    data = dict(state.data or {})
    s.delete(state)
    if state.kind == "bins" and _role(user) in LEADS:
        try:
            r = master.add_bins(s, data.get("loc", ""), text)
        except master.MasterError as exc:
            return _reply(s, chat, f"⚠ {escape(str(exc))}")
        audit(s, user.id, "bins_added", data.get("loc"), added=r["added"])
        _warehouse_card(s, chat, user, data.get("loc", ""),
                        note=f"🗄 {r['added']} та жавон қўшилди (жами {r['total']}).")
    elif state.kind == "note":
        task = s.get(Task, data.get("task_id", ""))
        if task is None:
            return None
        try:
            tasks.act(s, task, data.get("action", "problem"), user, note=text[:500])
        except tasks.TaskError as exc:
            return _reply(s, chat, escape(str(exc)))
        _reply(s, chat, ("🆘 Менежерингизга айтилди" if data.get("action") == "help" else "⚠ Менежерингизга хабар берилди")
               + f": {escape(task.title)}", keyboard=_keyboard(user))
    return None


def _set_state(s: Session, chat: str, kind: str, data: dict) -> None:
    state = s.get(BotState, chat)
    if state is None:
        s.add(BotState(chat_id=chat, kind=kind, data=data, expires_at=now_utc() + timedelta(minutes=NOTE_MINUTES)))
    else:
        state.kind, state.data, state.expires_at = kind, data, now_utc() + timedelta(minutes=NOTE_MINUTES)


def _callback(s: Session, cq: dict) -> None:
    chat = str(((cq.get("message") or {}).get("chat") or {}).get("id") or cq["from"]["id"])
    edit = (cq.get("message") or {}).get("message_id")
    user = people.by_telegram(s, cq["from"]["id"])
    if user is None:
        return None
    data = str(cq.get("data") or "")
    head, *parts = data.split(":")
    r = _role(user)
    try:
        if head == "t" and len(parts) == 2:
            return _task_button(s, chat, user, parts[0], parts[1])
        if head == "cw" and r in LEADS:
            return _count_wizard(s, chat, user, parts, edit)
        if head in ("cc", "ck", "cd") and r in LEADS:
            return _count_wizard(s, chat, user, parts, edit)
        if head == "wl" and r in LEADS:
            return _warehouses(s, chat, user, edit)
        if head == "wh" and r in LEADS and parts:
            return _warehouse_card(s, chat, user, parts[0], edit)
        if head == "wp" and r in LEADS and parts:
            p = master.switch_preview(s, parts[0])
            return _reply(s, chat, f"🔄 <b>{escape(parts[0])} ни OMAI'га ўтказиш</b>\nOMAI ҳисоби SAP'нинг ҳозирги "
                                   f"қолдиғидан бошланади: {p['positive']} та товар (манфий {p['negative']} та киритилмайди)"
                                   ". Шундан кейин бу омбордаги ҳар бир ҳаракатни омборчи сканерлайди, кейин бошланғич "
                                   "санаш ҳисобни текширади. SAP'да ҳеч нарса ўзгармайди.\nЎтказамизми?",
                          [[{"text": "✅ Ҳа, ўтказиш", "callback_data": f"wy:{parts[0]}"},
                            {"text": "← Бекор", "callback_data": f"wh:{parts[0]}"}]], edit=edit)
        if head == "wy" and r in LEADS and parts:
            res = master.switch_to_omai(s, parts[0], user)
            return _warehouse_card(s, chat, user, parts[0], edit,
                                   note=f"✅ {escape(parts[0])} энди OMAI'да: {res['opening_items']} та товар SAP "
                                        "қолдиғидан бошланди. Кейинги қадам — «Санаш бошлаш».")
        if head == "wb" and r in LEADS and parts:
            _set_state(s, chat, "bins", {"loc": parts[0]})
            return _reply(s, chat, f"🗄 {escape(parts[0])}: жавон номларини битта хабарда ёзинг, масалан: "
                                   "<code>G01-G20 FLOOR</code> (оралиқ ёки номлар).")
        if head == "ws" and r in LEADS and parts:
            staff = [u for u in s.scalars(select(User).where(User.active.is_(True),
                                                              User.role.in_([Role.staff.value, Role.custodian.value])))]
            if not staff:
                return _reply(s, chat, "Омборчи йўқ — Admin Bot'да 🏬 OMAI орқали «омборчи» беринг.", edit=edit)
            return _reply(s, chat, f"📥 {escape(parts[0])}: ким жойлаштиради?",
                          _people_buttons(sorted(staff, key=lambda u: (u.location_code != parts[0], u.name)),
                                          f"wss:{parts[0]}"), edit=edit)
        if head == "wss" and r in LEADS and len(parts) == 2:
            who = s.get(User, parts[1])
            t = warehouse.shelving_task(s, parts[0], who, _deadline(2))
            return _warehouse_card(s, chat, user, parts[0], edit,
                                   note=f"📥 Жойлаштириш топшириғи {escape(who.name)} га юборилди ({escape(t.title)}).")
        if head == "ap" and len(parts) == 2 and r in APPROVER_ROLES:
            return _approval_button(s, chat, user, parts[0], parts[1], edit)
        if head == "rt" and len(parts) == 2 and r in LEADS:
            from omai.models import ReturnCase

            rc = s.get(ReturnCase, parts[0])
            if rc is None or rc.status != "quarantine":
                return _reply(s, chat, "Бу қайтариш бўйича қарор аллақачон қилинган.", edit=edit)
            warehouse.decide_return(s, return_id=rc.id, accept=parts[1] == "ok", approver=user)
            return _reply(s, chat, f"↩ {escape(rc.sku)} × {rc.qty:g}: " + ("сотувга қайтарилди." if parts[1] == "ok"
                                                                          else "шикастланган деб белгиланди."), edit=edit)
        if head == "fb" and parts and r in LEADS:
            o = s.get(DispatchOrder, parts[0])
            if o is None:
                return _reply(s, chat, "Буюртма топилмади.", edit=edit)
            warehouse.grant_fallback(s, o.order_ref, user)
            return _reply(s, chat, f"🔓 {escape(o.order_ref)}: 2 соат ичида қўлда чиқаришга рухсат берилди. Омборчи "
                                   "иш саҳифасида «Топширдим» тугмасини қайта босади.", edit=edit)
        if head == "rl" and len(parts) == 2 and r in RELEASERS:
            o = s.get(DispatchOrder, parts[0])
            if o is None or o.release_status != "pending":
                return _reply(s, chat, "Бу буюртма бўйича қарор аллақачон қилинган.", edit=edit)
            warehouse.set_release(s, o.order_ref, parts[1] == "ok", f"{user.role}:{user.id}")
            return _reply(s, chat, f"🚚 {escape(o.order_ref)}: "
                                   + ("чиқаришга рухсат берилди." if parts[1] == "ok" else "рад этилди."), edit=edit)
    except (master.MasterError, StockError, tasks.TaskError) as exc:
        return _reply(s, chat, f"⚠ {escape(str(exc))}")
    return _reply(s, chat, "Бу тугма сизнинг ролингиз учун эмас ёки эскирган.")


def _task_button(s: Session, chat: str, user: User, task_id: str, action: str) -> None:
    task = s.get(Task, task_id)
    if task is None:
        return _reply(s, chat, "Топшириқ топилмади.")
    if action == "submit":   # a button from before 02.12: forms open in the work page now
        return _reply(s, chat, "Иш саҳифасида топширинг:", [[webapp_button("✅ Топшириш", f"/?task={task.id}")]])
    if action in ("help", "problem"):
        if task.assignee_id != user.id:
            return _reply(s, chat, "Бу сизнинг топшириғингиз эмас.")
        _set_state(s, chat, "note", {"task_id": task.id, "action": action})
        return _reply(s, chat, "Нима бўлганини битта хабар билан ёзинг — менежерингизга етказаман.")
    tasks.act(s, task, {"done": "submit"}.get(action, action), user,
              evidence={"note": "Telegram'да тасдиқланди"} if action == "done" else None)
    reply = {"start": "▶ Бошланди", "done": "✅ Топширилди — қабул қилинишини кутади", "accept": "✅ Қабул қилинди",
             "reopen": "↩ Қайтарилди"}.get(action, "Бажарилди")
    return _reply(s, chat, f"{reply}: {escape(task.title)}")


def _approval_button(s: Session, chat: str, user: User, approval_id: str, action: str, edit: int | None) -> None:
    from omai import counting

    a = s.get(Approval, approval_id)
    if a is None:
        return _reply(s, chat, "Тузатиш топилмади.", edit=edit)
    if action in ("ok", "no"):
        approvals.decide(s, a, user, action == "ok", "Telegram")
    elif action == "ex":
        c = s.get(Count, a.payload.get("count_id"))
        if c is None:
            return _reply(s, chat, "Санаш топилмади.", edit=edit)
        counting.apply_adjustment(s, c, a, user, poster=None)
    text, buttons = approval_card(s, a, user)
    return _reply(s, chat, text, buttons, edit=edit)


def _aware(d: datetime) -> datetime:
    from datetime import timezone
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def notify_approvers(s: Session, a: Approval, requester: User) -> int:
    """A new correction request: a card with ✅ / ❌ to every approver who may decide it (not the requester)."""
    n = 0
    for u in s.scalars(select(User).where(User.role.in_([x.value for x in APPROVER_ROLES]), User.active.is_(True),
                                          User.id != requester.id)):
        text, buttons = approval_card(s, a, u)
        tell(s, u, text, buttons, dedupe_key=f"approval:{a.id}:{u.id}")
        n += 1
    if n == 0:
        raise_exception(s, "no_approver", a.id, f"{a.id[:8]}: тузатишни тасдиқлайдиган одам йўқ", severity="high")
    return n


def notify_return(s: Session, rc, opener: User) -> int:
    """A return taken in (quarantined): managers / the owner decide in Telegram — back to sale or damaged."""
    item = s.get(Item, rc.sku)
    text = (f"↩ <b>Қайтарилди</b>: {escape(rc.sku)} {escape(item.name if item else '')} × {rc.qty:g}"
            + (f", серия {escape(rc.lot)}" if rc.lot else "") + f"\n{escape(rc.location_code)} · ҳужжат "
            f"{escape(rc.original_doc)} · қабул қилди: {escape(opener.name)}\nКарантинда. Текширувдан кейин қарор беринг:")
    buttons = [[{"text": "✅ Сотувга қайтариш", "callback_data": f"rt:{rc.id}:ok"},
                {"text": "❌ Шикастланган", "callback_data": f"rt:{rc.id}:no"}]]
    n = 0
    for u in s.scalars(select(User).where(User.role.in_([Role.manager.value, Role.owner.value]), User.active.is_(True))):
        tell(s, u, text, buttons, dedupe_key=f"return:{rc.id}:{u.id}")
        n += 1
    return n


def ask_fallback(s: Session, order_ref: str, actor: User) -> int:
    """A dispatch blocked by stale data: managers / the owner may allow a manual release (2 hours, this order only)."""
    o = s.scalar(select(DispatchOrder).where(DispatchOrder.order_ref == order_ref))
    if o is None:
        return 0
    n = 0
    for u in s.scalars(select(User).where(User.role.in_([Role.manager.value, Role.owner.value]), User.active.is_(True),
                                          User.id != actor.id)):
        tell(s, u, f"🔓 <b>{escape(order_ref)}</b>: {escape(actor.name)} топширмоқчи, лекин SAP / Billz маълумоти "
                   "эскирган — рақамли чиқариш тўхтатилди. Буюртмани текшириб, қўлда чиқаришга рухсат берасизми "
                   "(2 соат, фақат шу буюртма)?",
             [[{"text": "🔓 Рухсат", "callback_data": f"fb:{o.id}"}]], dedupe_key=f"fallback:{o.id}:{u.id}:{now_utc():%F%H}")
        n += 1
    return n


# ----------------------------------------------------------------- setup
COMMANDS = [{"command": "start", "description": "Бошлаш ва тугмалар"},
            {"command": "tasks", "description": "Очиқ топшириқларим"},
            {"command": "status", "description": "SAP, 1С, Billz ҳолати (раҳбарлар учун)"},
            {"command": "help", "description": "OMAI нима қила олади"}]


def register_webhook() -> str:
    """Point OMAI's own bot at this server (production only): webhook, commands, and the menu button that opens the
    work page. Returns a short status for the log — never the token."""
    if settings.telegram_token_is_company_bot:
        return "refused: company bot token"
    if not settings.telegram_configured:
        return "skipped: OMAI_TELEGRAM_BOT_TOKEN not set"
    if not settings.public_url.startswith("https://"):
        return "skipped: no public https address"
    base = f"https://api.telegram.org/bot{settings.omai_telegram_bot_token.get_secret_value()}"
    url = f"{settings.public_url}/telegram/webhook/{settings.derived_secret('telegram')}"
    try:
        with httpx.Client(timeout=15) as http:
            r = http.post(f"{base}/setWebhook", json={"url": url, "allowed_updates": ["message", "callback_query"]})
            http.post(f"{base}/setMyCommands", json={"commands": COMMANDS})
            http.post(f"{base}/setChatMenuButton", json={"menu_button": {
                "type": "web_app", "text": "OMAI", "web_app": {"url": f"{settings.public_url}/"}}})
        return "webhook set" if r.status_code == 200 and r.json().get("ok") else f"webhook failed: HTTP {r.status_code}"
    except httpx.HTTPError as exc:
        return f"webhook failed: {type(exc).__name__}"


def poll() -> None:
    """Test loop with a TEST bot: read updates, handle them, run reminders, send the outbox. Ctrl+C to stop."""
    if settings.telegram_token_is_company_bot:
        raise SystemExit("OMAI_TELEGRAM_BOT_TOKEN is a company bot's token (Admin / OPS Manager) — use OMAI's own bot")
    if not settings.telegram_configured:
        raise SystemExit("Set OMAI_TELEGRAM_BOT_TOKEN (a test bot) in .env")
    init_db()
    base = f"https://api.telegram.org/bot{settings.omai_telegram_bot_token.get_secret_value()}"
    offset = 0
    with httpx.Client(timeout=40) as http:
        me = http.get(f"{base}/getMe").json()
        print(f"Polling as @{me.get('result', {}).get('username')} — Ctrl+C to stop", flush=True)
        while True:
            r = http.get(f"{base}/getUpdates", params={"offset": offset, "timeout": 25})
            if r.status_code == 409:
                raise SystemExit("This bot has a webhook (it is used by a server). Use a separate test bot.")
            for upd in r.json().get("result", []):
                offset = upd["update_id"] + 1
                cq = upd.get("callback_query")
                if cq:
                    http.post(f"{base}/answerCallbackQuery", json={"callback_query_id": cq["id"]})
                with session_scope() as s:
                    q = handle_update(s, upd)
                    if q is not None:
                        user = people.by_telegram(s, q.telegram_id, lookup=False)
                        if user is not None:
                            answer(s, user, q.chat, q.text)
            with session_scope() as s:
                tasks.reminder_tick(s)
                deliver_outbox(s, http)
            time.sleep(0.5)


if __name__ == "__main__":
    poll()
