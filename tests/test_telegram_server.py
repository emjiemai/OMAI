"""The bot (02.12.2026): people known by their Telegram account (no /login), buttons by role, manager steps as taps
(switch a warehouse, start a count, shelves, approvals, releases), and questions in words answered by code."""

from __future__ import annotations

from datetime import timedelta

import httpx
from sqlalchemy import select

from omai import telegram_bot
from omai.config import settings
from omai.ledger import Line, record
from omai.models import (BotState, Count, DispatchOrder, ExternalBalance, Location, Outbox, Task, User,
                         now_utc)

CHATS = {"own": "1", "otabek": "2", "chk": "3", "mgr": "4", "acc": "5", "store": "6"}


def _link(s):
    for uid, chat in CHATS.items():
        s.get(User, uid).telegram_chat_id = chat
    s.flush()


def _out(s, before, chat):
    return [o.body for o in s.query(Outbox) if o.id not in before and o.to == chat]


def _say(s, chat, text, update_id=None):
    """Send one message; return the reply bodies it queued (answering a question in words like the server does)."""
    before = {o.id for o in s.query(Outbox)}
    upd = {"message": {"chat": {"id": int(chat), "type": "private"}, "from": {"id": int(chat)}, "text": text}}
    if update_id is not None:
        upd["update_id"] = update_id
    q = telegram_bot.handle_update(s, upd)
    if q is not None:
        user = s.scalar(select(User).where(User.telegram_chat_id == chat))
        telegram_bot.answer(s, user, q.chat, q.text)
    return _out(s, before, chat)


def _tap(s, chat, data, message_id=10):
    before = {o.id for o in s.query(Outbox)}
    telegram_bot.handle_update(s, {"callback_query": {"id": "q", "data": data, "from": {"id": int(chat)},
                                                      "message": {"message_id": message_id,
                                                                  "chat": {"id": int(chat)}}}})
    return _out(s, before, chat)


def _buttons(body):
    return [b for row in body.get("buttons") or [] for b in row]


def test_stranger_is_told_how_to_get_a_role(s):
    (body,) = _say(s, "999", "/start")
    assert "уланмагансиз" in body["text"] and "/xodimlar" in body["text"] and "999" in body["text"]
    assert "/login" not in body["text"] and body.get("remove_keyboard")


def test_keyboards_by_role_and_resends(s):
    _link(s)
    (body,) = _say(s, "1", "/start", 900)
    keys = [b["text"] for row in body["keyboard"] for b in row]
    assert telegram_bot.B_WH in keys and telegram_bot.B_RELEASE in keys          # owner
    assert _say(s, "1", "/start", 900) == []                                       # Telegram's resend: answered once
    (body,) = _say(s, "2", "/start")
    keys = [b["text"] for row in body["keyboard"] for b in row]
    assert telegram_bot.B_STATUS not in keys and telegram_bot.B_TASKS in keys     # staff
    (body,) = _say(s, "2", telegram_bot.B_STATUS)
    assert "ролингиз учун эмас" in body["text"]


def test_status_counts_only(s):
    from omai.models import Exception_

    _link(s)
    s.add(Exception_(kind="system_mismatch", ref="billz:G.A._01:FR265", detail="x"))
    s.flush()
    (body,) = _say(s, "4", telegram_bot.B_STATUS)
    assert "OMAI ҳолати" in body["text"] and "Billz: 1 та" in body["text"]


def test_switch_a_warehouse_and_count_wizard(s, monkeypatch):
    """🏬 → ⚪ 01 → «OMAI'га ўтказиш» → ✅ → «Санаш бошлаш» → counter → checker → deadline: a baseline count, no shell."""
    from omai import sources

    _link(s)
    s.add(Location(code="01", name="Асосий омборхона", kind="warehouse", sap_whs="01"))
    s.add(ExternalBalance(source="sap", location_code="01", sku="TANITA1", qty=4))
    s.flush()
    monkeypatch.setattr(sources, "is_stale", lambda *_a, **_k: False)
    (body,) = _say(s, "4", telegram_bot.B_WH)
    assert any(b["callback_data"] == "wh:01" for b in _buttons(body))
    (card,) = _tap(s, "4", "wh:01")
    assert any(b["callback_data"] == "wp:01" for b in _buttons(card)) and card["edit_message_id"] == 10
    (ask,) = _tap(s, "4", "wp:01")
    assert "1 та товар" in ask["text"]
    (done,) = _tap(s, "4", "wy:01")
    assert "энди OMAI'да" in done["text"] and s.get(Location, "01").movement_source == "omai"
    assert _tap(s, "2", "wy:05")[0]["text"].startswith("Бу тугма")                # staff can't
    (pick,) = _tap(s, "4", "cw:01")
    assert any(b["callback_data"] == "cc:01:otabek" for b in _buttons(pick))
    (pick,) = _tap(s, "4", "cc:01:otabek")
    assert not any(b["callback_data"].endswith(":otabek") for b in _buttons(pick))  # the counter can't check
    (pick,) = _tap(s, "4", "ck:01:otabek:chk")
    assert len(_buttons(pick)) == 4
    (made,) = _tap(s, "4", "cd:01:otabek:chk:2")
    assert "Санаш бошланди" in made["text"] and "бошланғич" in made["text"]
    c = s.scalar(select(Count).where(Count.location_code == "01"))
    assert c.kind == "baseline" and c.counter_id == "otabek" and c.checker_id == "chk"
    task = s.scalar(select(Task).where(Task.ref == f"count:{c.id}"))
    msg = next(o.body for o in s.query(Outbox) if o.to == "2" and o.body.get("buttons"))
    assert any(b.get("web_app") or b.get("url") for b in _buttons(msg))           # the form opens as a Mini App
    assert task.assignee_id == "otabek"
    assert "очиқ санаш бор" in _tap(s, "4", "cd:01:otabek:chk:2")[0]["text"]      # one open count at a time


def test_bins_by_typing_after_the_button(s):
    _link(s)
    (ask,) = _tap(s, "4", "wb:WH1")
    assert "G01-G20" in ask["text"] and s.get(BotState, "4").kind == "bins"
    (card,) = _say(s, "4", "X01-X03 floor")
    assert "3 та" in card["text"] or "4 та" in card["text"]
    assert s.get(BotState, "4") is None


def test_help_note_goes_to_the_manager(s):
    from omai import tasks

    _link(s)
    t = tasks.create(s, kind="safety_open", title="Очилиш", deadline=now_utc() + timedelta(hours=1),
                     assignee_id="otabek", location="WH1")
    (ask,) = _tap(s, "2", f"t:{t.id}:help")
    assert "битта хабар" in ask["text"]
    _say(s, "2", "калит йўқ")
    assert t.state == "blocked"
    assert any("калит йўқ" in o.body["text"] for o in s.query(Outbox) if o.to == "4")
    _tap(s, "2", f"t:{t.id}:start")
    (body,) = _tap(s, "2", f"t:{t.id}:done")
    assert "Топширилди" in body["text"] and t.state == "submitted"
    (waiting,) = [b for b in _say(s, "4", telegram_bot.B_TASKS) if "Қабул кутмоқда" in b["text"]]
    assert any(b["callback_data"] == f"t:{t.id}:accept" for b in _buttons(waiting))
    _tap(s, "4", f"t:{t.id}:accept")
    assert t.state == "accepted"


def test_approval_card_buttons_and_self_approval(s):
    from omai import approvals

    _link(s)
    a = approvals.request(s, action="write_off", payload={"sku": "TANITA1", "loc": "WH1", "book": 5, "counted": 4,
                                                          "diff": -1, "counted_by": ["otabek"]},
                          value=3_000_000, reason="кечиккан ҳужжат", requester=s.get(User, "chk"))
    n = telegram_bot.notify_approvers(s, a, s.get(User, "chk"))
    assert n == 3                                              # manager, accountant, owner — not the requester
    card = next(o.body for o in s.query(Outbox) if o.to == "4" and "ap:" in str(o.body))
    assert "Қиймати" in card["text"]                           # values for the roles that see costs
    (after,) = _tap(s, "4", f"ap:{a.id}:ok")
    assert a.status == "approved" and any(b["callback_data"] == f"ap:{a.id}:ex" for b in _buttons(after))


def test_release_by_accountant_only(s):
    _link(s)
    o = DispatchOrder(order_ref="SAP 1501", location_code="WH1", lines=[{"sku": "TANITA1", "qty": 1}])
    s.add(o)
    s.flush()
    bodies = _say(s, "5", telegram_bot.B_RELEASE)
    assert any(b["callback_data"] == f"rl:{o.id}:ok" for body in bodies for b in _buttons(body))
    assert _tap(s, "4", f"rl:{o.id}:ok")[0]["text"].startswith("Бу тугма")          # a manager doesn't release
    _tap(s, "5", f"rl:{o.id}:ok")
    assert o.release_status == "approved"


def test_questions_in_words_without_ai(s, monkeypatch):
    """No OpenRouter key: keywords route; the code computes the stock; staff see their own warehouse; IT no numbers."""
    monkeypatch.setattr(settings, "openrouter_api_key", type(settings.openrouter_api_key)(""))
    _link(s)
    record(s, idem_key="t:1", source="omai", kind="receipt", strict=False,
           lines=[Line(sku="TANITA1", qty=7, to_loc="WH1", to_bin="G01", to_cond="saleable")])
    s.add(ExternalBalance(source="sap", location_code="G05", sku="TANITA1", qty=2))
    s.add(User(id="9", name="IT Киши", role="it", telegram_chat_id="9"))
    s.flush()
    (body,) = _say(s, "4", "TAN1 нечта бор?")
    assert "TANITA1" in body["text"] and "OMAI WH1: сотувга бўш 7" in body["text"] and "G05 — 2" in body["text"]
    (body,) = _say(s, "2", "Tanita scale қаерда")
    assert "OMAI WH1" in body["text"] and "G05" not in body["text"]               # staff: own warehouse only
    (body,) = _say(s, "9", "TAN1 нечта")
    assert "миқдорлар кўрсатилмайди" in body["text"] and " 7" not in body["text"]  # IT: no figures
    (body,) = _say(s, "2", "абв")
    assert "Тушунмадим" in body["text"]


def test_register_webhook_sets_menu_button(monkeypatch):
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://omai-x.onrender.com")
    monkeypatch.setattr(settings, "omai_telegram_bot_token", type(settings.omai_telegram_bot_token)("123:abc"))
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen[req.url.path.rsplit("/", 1)[-1]] = req.content
        return httpx.Response(200, json={"ok": True})

    real = httpx.Client
    monkeypatch.setattr(telegram_bot.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert telegram_bot.register_webhook() == "webhook set"
    assert b"https://omai-x.onrender.com/telegram/webhook/" in seen["setWebhook"]
    assert "setMyCommands" in seen and b"web_app" in seen["setChatMenuButton"]


def test_register_webhook_skips_without_public_url(monkeypatch):
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    monkeypatch.setattr(settings, "omai_telegram_bot_token", type(settings.omai_telegram_bot_token)("123:abc"))
    assert telegram_bot.register_webhook().startswith("skipped")


def test_outbox_skips_people_who_never_opened_the_bot(s, monkeypatch):
    from omai.notify import deliver_outbox, queue

    monkeypatch.setattr(settings, "omai_telegram_bot_token", type(settings.omai_telegram_bot_token)("123:abc"))
    queue(s, "telegram", "42", {"text": "салом"})
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(403, json={"ok": False})))
    deliver_outbox(s, client)
    (m,) = [o for o in s.query(Outbox) if o.to == "42"]
    assert m.status == "skipped" and m.attempts == 0                              # no retries
