"""Questions in words: the AI only picks one of this person's actions; keywords when there is no AI."""

from __future__ import annotations

import json

import httpx

from omai import agent
from omai.config import settings


def test_actions_by_role():
    assert "warehouses" in agent.allowed("owner") and "warehouses" not in agent.allowed("staff")
    assert "releases" in agent.allowed("accountant") and "releases" not in agent.allowed("manager")
    assert "stock" in agent.allowed("it") and "status" in agent.allowed("it")   # IT: places only, no figures
    assert "my_tasks" not in agent.allowed("it")


def test_keywords():
    assert agent.keyword_route("010-02810-10 нечта бор?", "staff") == ("stock", {"query": "010-02810-10",
                                                                                  "location": None})
    assert agent.keyword_route("01 да санаш бошла", "manager")[0] == "start_count"
    assert agent.keyword_route("01 да санаш бошла", "manager")[1] == {"location": "01"}
    assert agent.keyword_route("тасдиқлаш керакми", "staff")[0] != "approvals"     # not this role's action
    assert agent.keyword_route("менинг топшириқларим", "staff")[0] == "my_tasks"
    assert agent.keyword_route("салом", "staff")[0] == "unknown"


def test_ai_route_and_refusals(monkeypatch):
    monkeypatch.setattr(settings, "openrouter_api_key", type(settings.openrouter_api_key)("k"))
    sent = {}

    def answer(content):
        def handler(req: httpx.Request) -> httpx.Response:
            sent["body"] = json.loads(req.content)
            return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})
        return httpx.MockTransport(handler)

    got = agent.ai_route("Fenix 8 қаерда?", "staff",
                         answer('```json\n{"action": "stock", "args": {"query": "Fenix 8", "location": null}}\n```'))
    assert got == ("stock", {"query": "Fenix 8", "location": None})
    assert sent["body"]["provider"] == {"data_collection": "deny"}                   # no keeping / training
    assert "warehouses" not in sent["body"]["messages"][0]["content"]               # only staff's actions offered
    assert agent.ai_route("x", "staff", answer('{"action": "warehouses", "args": {}}')) is None   # not allowed
    assert agent.ai_route("x", "staff", answer("not json")) is None


def test_no_key_means_keywords(monkeypatch):
    monkeypatch.setattr(settings, "openrouter_api_key", type(settings.openrouter_api_key)(""))
    assert agent.route("менинг топшириқларим", "staff") == ("my_tasks", {}, "keywords")
