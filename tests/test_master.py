"""The manager's steps without a shell: warehouses exist by themselves, switch to OMAI, shelves, the next count."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from omai import master
from omai.ledger import balance
from omai.models import Bin, ExternalBalance, Location, User, now_utc


def test_ensure_creates_the_sap_warehouses_once(s):
    first = master.ensure(s)
    assert first["created"] >= 18 and s.get(Location, "G.A._01").kind == "store"
    assert master.ensure(s)["created"] == 0


def test_expand_and_add_bins(s):
    assert master.expand(["G01-G03", "floor", "A8-10"]) == ["G01", "G02", "G03", "FLOOR", "A8", "A9", "A10"]
    with pytest.raises(master.MasterError):
        master.expand(["G01-G900"])
    assert master.add_bins(s, "WH1", "X01-X03")["added"] == 3
    assert master.add_bins(s, "WH1", "X02-X04, FLOOR")["added"] == 2
    assert set(master.bins_of(s, "WH1")) >= {"X01", "X04", "FLOOR"}


def test_switch_then_baseline_then_cycle(s, monkeypatch):
    from omai import counting, sources

    master.ensure(s)
    s.add(ExternalBalance(source="sap", location_code="01", sku="TANITA1", qty=4))
    s.add(ExternalBalance(source="sap", location_code="01", sku="FENIX8", qty=-1))
    s.flush()
    boss, staff, chk = s.get(User, "own"), s.get(User, "otabek"), s.get(User, "chk")
    deadline = now_utc() + timedelta(hours=8)
    with pytest.raises(master.MasterError):
        master.start_count(s, "01", staff, chk, deadline, boss)                  # still SAP's
    monkeypatch.setattr(sources, "is_stale", lambda *_a, **_k: True)
    with pytest.raises(master.MasterError):
        master.switch_to_omai(s, "01", boss)                                       # SAP stale: refused
    monkeypatch.setattr(sources, "is_stale", lambda *_a, **_k: False)
    assert master.switch_preview(s, "01") == {"items": 2, "positive": 1, "negative": 1}
    assert master.switch_to_omai(s, "01", boss) == {"opening_items": 1}
    assert balance(s, sku="TANITA1", loc="01") == 4
    with pytest.raises(master.MasterError):
        master.start_count(s, "01", staff, staff, deadline, boss)                 # counter = checker
    c = master.start_count(s, "01", staff, chk, deadline, boss)
    assert c.kind == "baseline" and [line.bin for line in c.lines] == [""]
    with pytest.raises(master.MasterError):
        master.start_count(s, "01", staff, chk, deadline, boss)                   # one open count at a time
    c.status = "closed"
    s.add(Bin(location_code="01", code="G01"))
    s.flush()
    monkeypatch.setattr(counting, "due_items", lambda *_a, **_k: [])
    nxt = master.start_count(s, "01", staff, chk, deadline, boss)
    assert nxt.kind == "full"                                                       # unshelved stock: counted as a whole
    assert s.scalars(select(Location).where(Location.movement_source == "omai")).first() is not None
