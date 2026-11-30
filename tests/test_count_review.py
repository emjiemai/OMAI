"""The checker's and approvers' screens: a submitted count is evaluated at once, the review stays blind while a line
is still to be (re)counted, and corrections go through approval by someone who neither asked nor counted."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from omai import auth, counting, db
from omai.ledger import Line, balance, record
from omai.models import Count, Task, User, now_utc


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from omai.api import app as appmod

    eng = db.make_engine(f"sqlite:///{tmp_path}/review.db")
    db.Base.metadata.create_all(eng)
    factory = sessionmaker(bind=eng, expire_on_commit=False)
    monkeypatch.setattr(appmod, "SessionLocal", factory)
    monkeypatch.setattr(appmod, "init_db", lambda: None)
    with factory() as s:
        from tests.conftest import seed
        seed(s)
        for uid in ("otabek", "chk", "own", "mgr"):
            s.get(User, uid).login, s.get(User, uid).pin_hash = uid, auth.hash_pin("1111")
        record(s, idem_key="opening:WH1:TANITA1", source="sap", kind="opening", strict=False,
               lines=[Line(sku="TANITA1", qty=5, to_loc="WH1", to_bin="G01", to_cond="saleable")])
        c = counting.create(s, location="WH1", counter=s.get(User, "otabek"), checker=s.get(User, "chk"),
                            deadline=now_utc() + timedelta(hours=5), skus=["TANITA1"], bins=["G01"])
        s.commit()
        cid = c.id
    tc = TestClient(appmod.app)
    tc.factory, tc.cid = factory, cid
    return tc


def _h(c, login):
    return {"Authorization": "Bearer " + c.post("/auth/login", json={"login": login, "pin": "1111"}).json()["token"]}


def _task(c, kind):
    with c.factory() as s:
        return s.scalar(select(Task).where(Task.kind == kind)).id


def _count(c, login, kind, qty):
    h = _h(c, login)
    tid = _task(c, kind)
    if kind == "count":
        c.post(f"/tasks/{tid}/start", json={}, headers=h)
    form = c.get(f"/counts/{c.cid}/form", headers=h).json()
    assert all("book" not in f and "qty" not in f for f in form)
    c.post(f"/counts/{c.cid}/submit", json={"entries": [{"line_id": form[0]["line_id"], "qty": qty}]}, headers=h)
    r = c.post(f"/tasks/{tid}/submit", json={"evidence": {"count": c.cid}}, headers=h)
    assert r.status_code == 200, r.text


def test_count_review_flow_from_the_pages(client):
    c = client
    assert c.get("/me/counts", headers=_h(c, "otabek")).status_code == 403          # staff: no review queue
    _count(c, "otabek", "count", 3)                                                  # book says 5

    chk = _h(c, "chk")
    queue = c.get("/me/counts", headers=chk).json()
    assert [q["status"] for q in queue] == ["recount"]                               # evaluated on submit
    line = c.get(f"/counts/{c.cid}/review", headers=chk).json()["lines"][0]
    assert line["status"] == "recount" and line["book"] is None                       # blind until recounted
    assert [r["qty"] for r in line["results"]] == [None]
    assert c.get("/approvals/open", headers=chk).status_code == 403                  # the checker approves nothing

    _count(c, "chk", "recount", 3)                                                   # independent, agrees
    line = c.get(f"/counts/{c.cid}/review", headers=chk).json()["lines"][0]
    assert line["status"] == "investigating" and line["book"] == 5
    assert [r["qty"] for r in line["results"]] == [3, 3]
    assert c.post(f"/counts/{c.cid}/lines/{line['id']}/adjustment", headers=chk).status_code == 409   # cause first
    c.post(f"/counts/{c.cid}/lines/{line['id']}/cause", json={"cause": "сотилган, ҳужжати йўқ"}, headers=chk)
    assert c.post(f"/counts/{c.cid}/lines/{line['id']}/adjustment", headers=chk).status_code == 200
    assert not c.get(f"/counts/{c.cid}/review", headers=chk).json()["can_close"]

    own = _h(c, "own")
    [a] = c.get("/approvals/open", headers=own).json()
    assert (a["action"], a["diff"], a["can_decide"], a["blocked"]) == ("write_off", -2, True, None)
    assert a["value"] == 6_000_000                                                    # the owner sees costs
    c.post(f"/approvals/{a['id']}/decide", json={"approve": True}, headers=own)
    [a] = c.get("/approvals/open", headers=own).json()
    assert a["status"] == "approved" and a["can_execute"]
    assert c.post(f"/approvals/{a['id']}/execute", headers=own).status_code == 200
    assert c.get("/approvals/open", headers=own).json() == []

    review = c.get(f"/counts/{c.cid}/review", headers=chk).json()
    assert review["can_close"] and review["lines"][0]["status"] == "resolved"
    assert c.post(f"/counts/{c.cid}/close", headers=chk).json()["status"] == "closed"
    with c.factory() as s:
        assert balance(s, sku="TANITA1", loc="WH1", bin_="G01") == 3
        assert s.get(Count, c.cid).status == "closed"


def test_counter_cannot_approve_own_count(client):
    c = client
    with c.factory() as s:
        s.get(User, "otabek").role = "manager"                                       # a counter who approves
        s.commit()
    _count(c, "otabek", "count", 3)
    _count(c, "chk", "recount", 3)
    chk = _h(c, "chk")
    lid = c.get(f"/counts/{c.cid}/review", headers=chk).json()["lines"][0]["id"]
    c.post(f"/counts/{c.cid}/lines/{lid}/cause", json={"cause": "x"}, headers=chk)
    c.post(f"/counts/{c.cid}/lines/{lid}/adjustment", headers=chk)
    [a] = c.get("/approvals/open", headers=_h(c, "otabek")).json()
    assert not a["can_decide"] and a["blocked"] == "сиз санагансиз"
    assert c.post(f"/approvals/{a['id']}/decide", json={"approve": True}, headers=_h(c, "otabek")).status_code == 409
