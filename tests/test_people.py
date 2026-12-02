"""People come from mgmg-agents' Admin Bot (omai_feed.people()), not from PINs (02.12.2026)."""

from __future__ import annotations

from omai import people, webapp
from omai.models import User


def row(tg, role, omai=None, loc=None, status="active", name="Каримов Алишер", address=None, week="1111100"):
    return {"telegram_user_id": tg, "name": name, "role": role, "status": status, "address": address,
            "omai_role": omai, "omai_location": loc, "work_days": week}


def test_effective_roles():
    assert people.effective(row(1, "operatsion_direktor")) == ("owner", None)
    assert people.effective(row(2, "ombor")) == ("staff", "01")
    assert people.effective(row(3, "it")) == ("it", None)
    assert people.effective(row(4, "garmin_sotuv")) == (None, None)               # no role until the admin gives one
    assert people.effective(row(5, "garmin_sotuv", "custodian", "G.A._01")) == ("custodian", "G.A._01")
    assert people.effective(row(6, "operatsion_direktor", "none")) == (None, None)
    assert people.effective(row(7, "ombor", status="revoked")) == (None, None)
    assert people.effective(row(8, "it", "checker", "01")) == ("checker", None)


def test_sync_creates_updates_and_switches_off(s):
    s.add(User(id="oldpin", name="PIN киши", role="owner", source="local"))
    s.flush()
    out = people.sync(s, [row(111, "operatsion_direktor", name="Умаров Шухрат"), row(222, "ombor", address="aka"),
                          row(333, "garmin_sotuv"), row(444, "it", "checker")])
    assert out["created"] == 3
    boss, ombor = s.get(User, "111"), s.get(User, "222")
    assert boss.role == "owner" and boss.telegram_chat_id == "111" and boss.source == "mgmg"
    assert ombor.role == "staff" and ombor.location_code == "01" and ombor.workdays == "01234"
    assert ombor.manager_id == "111"                                              # escalation: the owner
    assert s.get(User, "333") is None                                             # no OMAI role
    assert s.get(User, "oldpin").active is False                                  # PIN people switched off
    people.sync(s, [row(111, "operatsion_direktor"), row(222, "ombor", "none"), row(444, "it", "checker")])
    assert s.get(User, "222").active is False                                     # the admin took the role away
    people.sync(s, [])
    assert s.get(User, "111").active is False                                     # removed there → off here


def test_lookup_reads_mgmg_once_for_an_unknown_account(s, monkeypatch):
    from omai.config import settings

    monkeypatch.setattr(settings, "mgmg_sap_reader_url", type(settings.mgmg_sap_reader_url)("postgresql://x"))
    monkeypatch.setattr(people, "_last_read", 0.0)
    calls = []
    monkeypatch.setattr(people, "read", lambda: calls.append(1) or [row(555, "ombor")])
    assert people.by_telegram(s, 555).role == "staff" and len(calls) == 1
    assert people.by_telegram(s, 556) is None and len(calls) == 1                 # at most once a minute


def test_polite_address():
    assert people.polite(User(id="1", name="Каримов Алишер", role="staff", address="aka")) == "Алишер ака"
    assert people.polite(User(id="2", name="Шухрат Умаров", role="owner")) == "Шухрат"
    assert people.polite(User(id="3", name="Нажотова Зайнабхон", role="accountant", address="opa")) == "Зайнабхон опа"


def test_webapp_signature():
    import json
    import time

    good = webapp.sign({"auth_date": str(int(time.time())), "user": json.dumps({"id": 7}), "query_id": "x"}, "1:a")
    assert webapp.verify(good, "1:a")["id"] == 7
    assert webapp.verify(good, "1:b") is None
    assert webapp.verify(good.replace("query_id=x", "query_id=y"), "1:a") is None
    assert webapp.verify("", "1:a") is None
    old = webapp.sign({"auth_date": str(int(time.time()) - 90000), "user": json.dumps({"id": 7})}, "1:a")
    assert webapp.verify(old, "1:a") is None
