"""Who may use OMAI — taken from mgmg-agents, like AIPRO does (02.12.2026, the owner: «we have admin panel, we are gonna
use it from there»).

There are no OMAI logins, PINs or web admin page. A person registers in OPS Manager Bot as usual and is approved in
Admin Bot; the admin sets their OMAI role on their /xodimlar card (mgmg-agents ``org_bot/omai_access.py``). OMAI reads
``omai_feed.people()`` (``scripts/mgmg_reader.sql``, read-only) every 15 minutes, at start, and at once when an unknown
Telegram account writes to the bot, and keeps ``users`` in step:

* the OMAI role: the one the admin set, else by their role there (the Director → owner, Омбор → staff at 01, IT → it);
  ``'none'`` or no role → no access;
* ``users.id`` = ``users.telegram_chat_id`` = their Telegram id (a private chat's id is the user's id);
* name, ака/опа, work days (reminders stay inside them) — nothing else crosses over;
* someone removed there, or left without a role, is switched off here (``active = false``; their history stays);
* people OMAI made itself before 02.12 (PIN logins) are switched off once anyone comes from mgmg.
"""

from __future__ import annotations

import re
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from omai.config import settings
from omai.ledger import audit
from omai.models import ROLE_UZ, Role, User

ROLES = {r.value for r in Role}
DEFAULTS = {"operatsion_direktor": "owner", "ombor": "staff", "it": "it"}   # the same rule as omai_access.effective
DEFAULT_LOCATION = {"ombor": "01"}
LOCATION_ROLES = {"staff", "custodian"}
_last_read = 0.0


class PeopleError(RuntimeError):
    pass


def read() -> list[dict[str, Any]]:
    """``omai_feed.people()`` as dicts. Raises ``PeopleError`` with the error class only (a libpq message can carry the
    host or the user)."""
    import psycopg

    url = settings.mgmg_sap_reader_url.get_secret_value()
    if not url:
        raise PeopleError("MGMG_SAP_READER_URL is not set")
    try:
        with psycopg.connect(url, connect_timeout=10, options="-c default_transaction_read_only=on") as conn:
            cur = conn.execute("SELECT telegram_user_id, name, role, status, address, omai_role, omai_location, "
                               "work_days FROM omai_feed.people()")
            cols = [d.name for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
    except psycopg.Error as exc:
        raise PeopleError(f"mgmg database: {type(exc).__name__}") from None


def effective(row: dict[str, Any]) -> tuple[str | None, str | None]:
    """(OMAI role or None, warehouse or None) for one ``omai_feed.people()`` row."""
    if (row.get("status") or "active") != "active":
        return None, None
    explicit = (row.get("omai_role") or "").strip()
    if explicit == "none":
        return None, None
    role = explicit if explicit in ROLES else DEFAULTS.get(row.get("role") or "")
    if role is None:
        return None, None
    loc = (row.get("omai_location") or "").strip() if explicit in ROLES else DEFAULT_LOCATION.get(row.get("role") or "", "")
    return role, (loc or None) if role in LOCATION_ROLES else None


def workdays(week: str | None) -> str:
    """mgmg's seven '1'/'0' (Monday first) → OMAI's digits of working weekdays ("01234" = Mon–Fri)."""
    week = (week or "").strip()
    if len(week) != 7 or set(week) - {"0", "1"}:
        return "01234"
    return "".join(str(i) for i, d in enumerate(week) if d == "1") or "01234"


def sync(s: Session, rows: list[dict[str, Any]]) -> dict[str, int]:
    """Bring ``users`` in step with mgmg's people. Never switches everyone off on an empty answer."""
    out = {"active": 0, "created": 0, "changed": 0, "off": 0}
    wanted: dict[str, dict[str, Any]] = {}
    for r in rows:
        tg = r.get("telegram_user_id")
        role, loc = effective(r)
        if tg and role:
            wanted[str(int(tg))] = {"role": role, "location": loc, "row": r}
    managers = [k for k, w in wanted.items() if w["role"] == Role.manager.value] or \
        [k for k, w in wanted.items() if w["role"] == Role.owner.value]
    for uid, w in wanted.items():
        r = w["row"]
        fields = {"name": (str(r.get("name") or "").strip() or uid)[:120], "role": w["role"],
                  "telegram_chat_id": uid, "location_code": w["location"], "mgmg_role": (r.get("role") or None),
                  "address": (r.get("address") or None), "workdays": workdays(r.get("work_days")),
                  "source": "mgmg", "active": True,
                  "manager_id": next((m for m in managers if m != uid), None)
                  if w["role"] in (Role.staff.value, Role.custodian.value, Role.checker.value) else None}
        u = s.get(User, uid)
        if u is None:
            s.add(User(id=uid, **fields))
            audit(s, None, "user_from_mgmg", uid, role=w["role"])
            out["created"] += 1
        else:
            diff = {k: v for k, v in fields.items() if getattr(u, k) != v}
            if diff:
                for k, v in diff.items():
                    setattr(u, k, v)
                if {"role", "active", "location_code"} & set(diff):
                    audit(s, None, "user_from_mgmg_changed", uid, fields=sorted(diff))
                out["changed"] += 1
        out["active"] += 1
    for u in s.scalars(select(User).where(User.active.is_(True))):
        if u.id in wanted:
            continue
        if u.source == "mgmg" or (u.source != "mgmg" and wanted):
            u.active = False
            audit(s, None, "user_off", u.id, source=u.source)
            out["off"] += 1
    s.flush()
    return out


def refresh(s: Session, *, force: bool = False) -> dict[str, int] | None:
    """Read mgmg's people and sync — at most once a minute unless forced. None when not configured or unreadable."""
    global _last_read
    if not settings.mgmg_feed_configured:
        return None
    if not force and time.monotonic() - _last_read < 60:
        return None
    _last_read = time.monotonic()
    try:
        rows = read()
    except PeopleError:
        return None
    return sync(s, rows)


def by_telegram(s: Session, telegram_id: int | str, *, lookup: bool = True) -> User | None:
    """The active person behind a Telegram account; an unknown account makes OMAI read mgmg's people once (a role
    the admin has just given works at once, not after 15 minutes)."""
    tid = str(telegram_id)
    u = s.scalar(select(User).where(User.telegram_chat_id == tid, User.active.is_(True)))
    if u is None and lookup and refresh(s) is not None:
        u = s.scalar(select(User).where(User.telegram_chat_id == tid, User.active.is_(True)))
    return u


def label(u: User) -> str:
    return ROLE_UZ.get(u.role, u.role) + (f" · {u.location_code}" if u.location_code else "")


_SURNAME = re.compile(r"(ов|ова|ев|ева|ёв|ёва|ий|ая|зода|заде|ович|овна|евич|евна)$")


def polite(u: User) -> str:
    """How the bot addresses someone — mgmg's rule (``names.call_name``): the first name (the word without a surname
    ending), then ака / опа when the admin set it there (never guessed)."""
    words = (u.name or "").split()
    first = next((w for w in words if not _SURNAME.search(w.lower())), words[0] if words else "")
    suffix = {"aka": "ака", "opa": "опа"}.get(u.address or "", "")
    return " ".join(x for x in (first[:1].upper() + first[1:], suffix) if x) or u.name
