"""Outgoing messages go through the outbox (AIPRO / MIYA rows stay queued for those agents to read from the
shared database; no extra webhook settings): written in the same transaction as the change that caused
them, sent by ``deliver_outbox`` with retries. A restart never loses or doubles a message."""

from __future__ import annotations

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from omai.config import settings
from omai.models import Outbox, User, now_utc

MAX_ATTEMPTS = 8


def queue(s: Session, channel: str, to: str | None, body: dict, dedupe_key: str | None = None) -> Outbox | None:
    if dedupe_key and s.scalar(select(Outbox).where(Outbox.dedupe_key == dedupe_key)):
        return None
    msg = Outbox(channel=channel, to=to, body=body, dedupe_key=dedupe_key)
    s.add(msg)
    s.flush()
    return msg


def tell(s: Session, user: User | None, text: str, buttons: list[list[dict]] | None = None,
         dedupe_key: str | None = None) -> Outbox | None:
    """A Telegram message to one person (dropped silently if they have no chat yet — the task still shows in
    their workspace)."""
    if user is None:
        return None
    return queue(s, "telegram", user.telegram_chat_id or f"user:{user.id}",
                 {"text": text, "buttons": buttons or [], "user_id": user.id}, dedupe_key)


# Tasks done on a form (blind count, receiving, shelving): «Топшириш» opens the work page inside Telegram (a Mini App,
# signed in by the Telegram account — omai/webapp.py). Everything else is confirmed with one tap.
FORM_KINDS = {"count", "recount", "receive", "shelving", "pick", "transfer_out", "transfer_in", "inspect_return"}


def webapp_button(text: str, path: str = "/") -> dict:
    """An inline button that opens an OMAI page inside Telegram; a plain link where there is no https address (a
    laptop), so the button still works there."""
    url = settings.public_url + path
    if url.startswith("https://"):
        return {"text": text, "web_app": {"url": url}}
    return {"text": text, "url": url}


def task_buttons(task_id: str, kind: str | None = None) -> list[list[dict]]:
    submit = (webapp_button("✅ Топшириш", f"/?task={task_id}") if kind in FORM_KINDS
              else {"text": "✅ Бажарилди", "callback_data": f"t:{task_id}:done"})
    return [[{"text": "▶ Бошлаш", "callback_data": f"t:{task_id}:start"},
             {"text": "🆘 Ёрдам керак", "callback_data": f"t:{task_id}:help"}],
            [{"text": "⚠ Муаммо", "callback_data": f"t:{task_id}:problem"}, submit]]


def _send(client: httpx.Client, m: Outbox) -> None:
    if settings.dry_run:
        raise _Skip()
    if m.channel == "telegram":
        if not settings.telegram_configured or not m.to or m.to.startswith("user:"):
            raise _Skip()  # no channel: the workspace shows the task anyway
        payload: dict = {"chat_id": m.to, "text": m.body["text"], "parse_mode": "HTML",
                         "disable_web_page_preview": True}
        method = "sendMessage"
        if m.body.get("edit_message_id"):     # a step of a button flow: the same message changes in place
            method = "editMessageText"
            payload["message_id"] = m.body["edit_message_id"]
            payload["reply_markup"] = {"inline_keyboard": m.body.get("buttons") or []}
        elif m.body.get("buttons"):
            payload["reply_markup"] = {"inline_keyboard": m.body["buttons"]}
        elif m.body.get("keyboard"):   # the buttons that stay under the message box
            payload["reply_markup"] = {"keyboard": m.body["keyboard"], "resize_keyboard": True, "is_persistent": True}
        elif m.body.get("remove_keyboard"):
            payload["reply_markup"] = {"remove_keyboard": True}
        r = client.post(f"https://api.telegram.org/bot{settings.omai_telegram_bot_token.get_secret_value()}/{method}",
                        json=payload)
        if r.status_code == 403 or (r.status_code == 400 and method == "sendMessage" and "chat not found" in r.text):
            raise _Skip()   # the person hasn't opened OMAI's bot yet (or blocked it): no retries
        if r.status_code == 400 and method == "editMessageText" and "not modified" in r.text:
            return          # the same text and buttons again: nothing to change
        r.raise_for_status()
    else:
        raise ValueError(f"unknown channel {m.channel}")


class _Skip(Exception):
    pass


def deliver_outbox(s: Session, client: httpx.Client | None = None, limit: int = 100) -> int:
    """Send what is queued; returns how many were sent. A message with no channel configured is skipped."""
    sent = 0
    rows = s.scalars(select(Outbox).where(Outbox.status == "queued", Outbox.channel == "telegram").order_by(Outbox.created_at).limit(limit)).all()
    own = client is None
    client = client or httpx.Client(timeout=20)
    try:
        for m in rows:
            try:
                _send(client, m)
                m.status, m.sent_at = "sent", now_utc()
                sent += 1
            except _Skip:
                m.status = "skipped"
            except Exception as exc:  # noqa: BLE001
                m.attempts += 1
                m.last_error = str(exc)[:500]
                if m.attempts >= MAX_ATTEMPTS:
                    m.status = "failed"
    finally:
        if own:
            client.close()
    return sent
