"""The work page's forms (02.12.2026): picking + handover, transfers (send, blind receipt, create), returns with the
manager's decision in the bot, goods to a technician, and the count as Excel (download blank, upload filled)."""

from __future__ import annotations

from datetime import timedelta
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from omai import auth, counting, db, telegram_bot, warehouse
from omai.ledger import Line, balance, record
from omai.models import DispatchOrder, Outbox, ReturnCase, Task, Transfer, User, now_utc


@pytest.fixture()
def c(tmp_path, monkeypatch):
    from omai.api import app as appmod

    eng = db.make_engine(f"sqlite:///{tmp_path}/forms.db")
    db.Base.metadata.create_all(eng)
    factory = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(appmod, "SessionLocal", factory)
    monkeypatch.setattr(appmod, "init_db", lambda: None)
    with factory() as s:
        from tests.conftest import seed
        seed(s)
        for uid, chat in (("otabek", "2"), ("mgr", "4"), ("own", "1"), ("store", "6")):
            s.get(User, uid).telegram_chat_id = chat
        record(s, idem_key="t:open", source="omai", kind="receipt", strict=False,
               lines=[Line(sku="TANITA1", qty=5, to_loc="WH1", to_bin="G01", to_cond="saleable")])
        s.commit()
    tc = TestClient(appmod.app)
    tc.factory = factory
    return tc


def H(uid):
    return {"Authorization": "Bearer " + auth.issue(uid)}


def test_pick_then_handover_with_fallback_granted_in_the_bot(c, monkeypatch):
    with c.factory() as s:
        s.add(DispatchOrder(order_ref="SAP 1501", location_code="WH1", lines=[{"sku": "TANITA1", "qty": 2}],
                            release_status="approved"))
        s.commit()
    f = c.get("/orders/SAP 1501/form", headers=H("otabek")).json()
    assert f["lines"][0]["plan"] == [{"bin": "G01", "lot": "", "qty": 2.0}] and f["release"] == "approved"
    r = c.post("/orders/SAP 1501/pick", headers=H("otabek"), json={"scans": [{"sku": "TANITA1", "qty": 2, "bin": "G01"}]})
    assert r.status_code == 200 and r.json()["status"] == "picked"
    monkeypatch.setattr(warehouse, "stale_critical", lambda s: ["sap"])
    r = c.post("/orders/SAP 1501/dispatch", headers=H("otabek"), json={"handover": {"received_by": "Алишер"}})
    assert r.status_code == 409 and "эскирган" in r.json()["detail"]
    with c.factory() as s:
        card = next(o for o in s.scalars(select(Outbox)) if o.to == "4" and "fb:" in str(o.body))
        assert "🔓" in card.body["text"]                                   # the manager is asked in Telegram
        r = c.post("/orders/SAP 1501/dispatch", headers=H("otabek"),
                   json={"handover": {"received_by": "Алишер"}, "manual_override_by": "mgr"})
        assert r.status_code == 409                                        # a name in the form is not enough
        o = s.scalar(select(DispatchOrder))
        telegram_bot.handle_update(s, {"callback_query": {"id": "q", "data": f"fb:{o.id}", "from": {"id": 4},
                                                          "message": {"message_id": 1, "chat": {"id": 4}}}})
        s.commit()
    r = c.post("/orders/SAP 1501/dispatch", headers=H("otabek"), json={"handover": {"received_by": "Алишер"}})
    assert r.status_code == 200, r.text
    with c.factory() as s:
        assert balance(s, sku="TANITA1", loc="WH1") == 3 and s.scalar(select(DispatchOrder)).status == "dispatched"


def test_transfer_create_send_and_blind_receipt(c):
    r = c.post("/transfers", headers=H("mgr"), json={"from_loc": "WH1", "to_loc": "ST1",
                                                      "lines": [{"sku": "TANITA1", "qty": 2}]})
    assert r.status_code == 200
    tid = r.json()["id"]
    with c.factory() as s:
        assert s.scalar(select(Task).where(Task.kind == "transfer_out")).assignee_id == "otabek"   # the source's lead
    out = c.get(f"/transfers/{tid}/form", headers=H("otabek")).json()
    assert out["step"] == "out" and out["lines"][0]["qty"] == 2
    assert c.post(f"/transfers/{tid}/dispatch", headers=H("otabek"),
                  json={"scans": [{"sku": "TANITA1", "qty": 2, "bin": "G01"}]}).status_code == 200
    inn = c.get(f"/transfers/{tid}/form", headers=H("store")).json()
    assert inn["step"] == "in" and "qty" not in inn["lines"][0] and "plan" not in inn["lines"][0]   # blind
    r = c.post(f"/transfers/{tid}/receive", headers=H("store"),
               json={"scans": [{"sku": "TANITA1", "qty": 1}, {"sku": "TANITA1", "qty": 1, "damaged": True}]})
    assert r.status_code == 200 and r.json()["status"] == "received"
    with c.factory() as s:
        assert s.get(Transfer, tid).status == "received"
        assert balance(s, sku="TANITA1", loc="ST1", cond="quarantine") == 1


def test_return_decided_in_the_bot_and_technician_issue(c):
    with c.factory() as s:
        record(s, idem_key="t:sale", source="omai", kind="dispatch", doc_ref="SAP 1499", strict=False,
               lines=[Line(sku="TANITA1", qty=1, from_loc="WH1", from_bin="G01", from_cond="saleable")])
        s.commit()
    r = c.post("/returns", headers=H("otabek"), json={"original_doc": "SAP 1499", "sku": "TANITA1", "qty": 1,
                                                       "location": "WH1"})
    assert r.status_code == 200
    rid = r.json()["id"]
    assert c.get("/returns/open", headers=H("otabek")).status_code == 403
    assert [x["id"] for x in c.get("/returns/open", headers=H("mgr")).json()] == [rid]
    with c.factory() as s:
        assert any(f"rt:{rid}:ok" in str(o.body) for o in s.scalars(select(Outbox)) if o.to == "4")
        telegram_bot.handle_update(s, {"callback_query": {"id": "q", "data": f"rt:{rid}:ok", "from": {"id": 4},
                                                          "message": {"message_id": 1, "chat": {"id": 4}}}})
        s.commit()
        assert s.get(ReturnCase, rid).status == "accepted"
    r = c.post("/technician/issue", headers=H("otabek"), json={"sku": "TANITA1", "qty": 1, "from_loc": "WH1",
                                                                "from_bin": "G01", "technician_loc": "TECH1", "days": 3})
    assert r.status_code == 200, r.text
    with c.factory() as s:
        assert balance(s, sku="TANITA1", loc="TECH1") == 1
        assert s.scalar(select(Task).where(Task.kind == "tech_return")) is not None
    assert c.post("/technician/issue", headers=H("otabek"), json={"sku": "TANITA1", "qty": 1, "from_loc": "WH1",
                                                                   "technician_loc": "ST1"}).status_code == 409


def test_count_excel_download_and_upload(c):
    from openpyxl import Workbook, load_workbook

    with c.factory() as s:
        cnt = counting.create(s, location="WH1", counter=s.get(User, "otabek"), checker=s.get(User, "chk"),
                              deadline=now_utc() + timedelta(hours=3), skus=["TANITA1"], bins=["G01"])
        s.commit()
        cid = cnt.id
    r = c.get(f"/counts/{cid}/form.xlsx?t={auth.issue('otabek')}")
    assert r.status_code == 200
    ws = load_workbook(BytesIO(r.content)).active
    head = [x.value for x in ws[1]]
    assert head == ["line_id", "bin", "sku", "name", "lot", "qty"] and ws.max_row == 2   # blind: qty empty
    assert ws.cell(2, 6).value is None
    wb = Workbook()
    out = wb.active
    out.append(head)
    out.append([ws.cell(2, 1).value, "G01", "TANITA1", "Tanita scale", None, 5])
    buf = BytesIO()
    wb.save(buf)
    r = c.post(f"/counts/{cid}/import", headers=H("otabek"),
               files={"file": ("c.xlsx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    assert r.status_code == 200, r.text
    with c.factory() as s:
        from omai.models import Count
        line = s.get(Count, cid).lines[0]
        assert [x.qty for x in line.results] == [5]
