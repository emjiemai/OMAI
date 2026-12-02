"""People write to OMAI's bot in their own words — like AIPRO and the company's OPS Manager Bot (02.12.2026):

    «Fenix 8 қаерда, нечта бор?»   → stock          «санаш қандай кетяпти?»      → counts
    «менинг топшириқларим»          → my_tasks       «01 да санаш бошла»          → start_count
    «тасдиқлаш керак нарсалар»      → approvals      «чиқаришга рухсат кутаётган» → releases
    «омборлар»                      → warehouses     «SAP янгими?»                → status

How a message becomes an action (``route``): the AI reads it with the list of actions THIS person's role may use and
answers ``{"action": …, "args": {…}}``; without AI (no key, the day's limit, provider down) a keyword reading is used.
The AI never answers itself and never writes a number: the bot's code does every look-up, every role check again and
every count (``telegram_bot.py``). What leaves for the AI: the person's message and the action list — no stock, no
names, no costs. Providers that keep or train on prompts are refused (``data_collection: deny``).
"""

from __future__ import annotations

import json
import re
import time
from datetime import date

import httpx

from omai.config import settings
from omai.models import Role

URL = "https://openrouter.ai/api/v1/chat/completions"
EVERYONE = {r.value for r in Role}
FLOOR = {Role.staff.value, Role.custodian.value, Role.checker.value, Role.manager.value, Role.accountant.value,
         Role.owner.value}
LEADS = {Role.manager.value, Role.owner.value}
APPROVERS = {Role.manager.value, Role.accountant.value, Role.owner.value}

# action → (roles that may use it, what it does — the AI's catalogue)
ACTIONS: dict[str, tuple[set[str], str]] = {
    "help": (EVERYONE, "what OMAI can do and how"),
    "my_tasks": (FLOOR, "the person's own open tasks"),
    "workspace": (FLOOR, "open the work page (count forms, receiving, shelving, approvals)"),
    "stock": (EVERYONE, "how many of an item are where (by warehouse and shelf); args: query = the item's code or name as "
                     "written, location = a warehouse code like 01 or G.A._01 if named, else null"),
    "counts": ({Role.checker.value} | APPROVERS, "the state of physical counts"),
    "start_count": (LEADS, "start a physical count at a warehouse; args: location = warehouse code if named, else null"),
    "approvals": (APPROVERS, "stock corrections waiting for a decision"),
    "releases": ({Role.accountant.value, Role.owner.value}, "customer orders waiting for release before dispatch"),
    "warehouses": (LEADS, "the warehouses, which ones OMAI runs, switching one to OMAI, shelves"),
    "status": (APPROVERS | {Role.it.value}, "data freshness of SAP / 1C / Billz and open problems"),
    "people": (LEADS | {Role.it.value}, "who is connected to OMAI and with which role"),
}


def allowed(role: str) -> list[str]:
    return [a for a, (roles, _w) in ACTIONS.items() if role in roles]


# ----------------------------------------------------------------- keywords (no AI)
_KEYWORDS: list[tuple[str, tuple[str, ...]]] = [
    ("approvals", ("тасдиқ", "tasdiq", "тузатиш", "tuzatish")),
    ("releases", ("чиқариш", "chiqarish", "рухсат", "ruxsat", "отгруз", "жўнат", "jo'nat")),
    ("start_count", ("санаш бошла", "sanash boshla", "санашни бошла", "инвентаризация бошла")),
    ("counts", ("санаш", "sanash", "инвентар", "inventar")),
    ("people", ("кимлар", "kimlar", "одамлар", "odamlar", "уланган", "ulangan")),
    ("status", ("ҳолат", "holat", "status", "янгими", "yangimi", "sap", "1с", "1c", "billz")),
    ("warehouses", ("омборлар", "omborlar", "склад", "жавон", "javon", "ўтказ", "o'tkaz")),
    ("my_tasks", ("топшириқ", "topshiriq", "вазифа", "vazifa", "ишларим", "ishlarim")),
    ("workspace", ("саҳифа", "sahifa", "сайт", "форма", "forma")),
    ("stock", ("қолдиқ", "qoldiq", "қанча", "qancha", "нечта", "nechta", "қаерда", "qayerda", "бор ми", "борми",
               "bormi", "where", "stock")),
    ("help", ("ёрдам", "yordam", "help", "нима қила", "nima qila")),
]
_CODE = re.compile(r"\b[0-9A-Za-z][0-9A-Za-z.\-_/]{3,}\b")
# A warehouse code as a word of its own («01 да», «G.A._01 омборда») — never a piece of an item code (010-02810-10).
_WHS = re.compile(r"(?:^|(?<=\s))(G\.A\._0\d|\d{2})(?=$|\s|[?,.!:;])", re.IGNORECASE)


def keyword_route(text: str, role: str) -> tuple[str, dict]:
    low = text.lower()
    ok = allowed(role)
    loc = _WHS.search(text)
    for action, stems in _KEYWORDS:
        if action in ok and any(stem in low for stem in stems):
            if action == "stock":
                return action, {"query": _strip_words(text), "location": loc.group(1).upper() if loc else None}
            if action == "start_count":
                return action, {"location": loc.group(1).upper() if loc else None}
            return action, {}
    if "stock" in ok and _CODE.search(text) and any(ch.isdigit() for ch in text):
        return "stock", {"query": _strip_words(text), "location": None}   # a bare item code
    return "unknown", {}


_FILLER = {"қаерда", "qayerda", "нечта", "nechta", "қанча", "qancha", "бор", "bor", "борми", "bormi", "ми", "mi",
           "қолдиқ", "qoldiq", "қолдиғи", "qoldig'i", "дан", "da", "да", "омборда", "omborda", "товар", "tovar", "?"}


def _strip_words(text: str) -> str:
    words = [w.strip("?,.!«»\"'") for w in text.split()]
    kept = [w for w in words if w and w.lower() not in _FILLER and not _WHS.fullmatch(w)]
    return " ".join(kept)[:80]


# ----------------------------------------------------------------- AI
class _Budget:
    def __init__(self) -> None:
        self.day: date | None = None
        self.calls = 0
        self.failures = 0
        self.paused_until = 0.0

    def ok(self) -> bool:
        if self.day != date.today():
            self.day, self.calls = date.today(), 0
        return self.calls < settings.omai_ai_daily_limit and time.monotonic() >= self.paused_until

    def spent(self) -> None:
        self.calls += 1

    def failed(self) -> None:
        self.failures += 1
        if self.failures >= 3:   # three failures in a row → no AI for 10 minutes
            self.paused_until, self.failures = time.monotonic() + 600, 0


budget = _Budget()


def ai_available() -> bool:
    return bool(settings.openrouter_api_key.get_secret_value().strip()) and budget.ok()


def _system(role: str) -> str:
    catalogue = "\n".join(f"- {a}: {ACTIONS[a][1]}" for a in allowed(role))
    return ("You route messages written to a warehouse assistant bot (Uzbek, Cyrillic or Latin; sometimes Russian) to "
            "ONE action. Answer only JSON: {\"action\": \"<name>\", \"args\": {...}}. Actions this person may use:\n"
            f"{catalogue}\n- unknown: none of these fits\n"
            "Never invent item codes or numbers; copy the item as the person wrote it.")


def ai_route(text: str, role: str, transport: httpx.BaseTransport | None = None) -> tuple[str, dict] | None:
    """The AI's reading, or None (no key, limit, failure, or an answer that isn't one of this person's actions)."""
    if not ai_available():
        return None
    models = [settings.omai_ai_model, *[m.strip() for m in settings.omai_ai_fallback_models.split(",") if m.strip()]]
    headers = {"Authorization": f"Bearer {settings.openrouter_api_key.get_secret_value()}",
               "X-Title": "OMAI warehouse bot"}
    with httpx.Client(timeout=20, transport=transport) as http:
        for model in models[:2]:
            budget.spent()
            try:
                r = http.post(URL, headers=headers, json={
                    "model": model, "temperature": 0, "max_tokens": 200,
                    "provider": {"data_collection": "deny"},
                    "messages": [{"role": "system", "content": _system(role)},
                                 {"role": "user", "content": text[:500]}]})
                r.raise_for_status()
                content = r.json()["choices"][0]["message"]["content"] or ""
            except (httpx.HTTPError, KeyError, IndexError, ValueError):
                budget.failed()
                continue
            budget.failures = 0
            m = re.search(r"\{.*\}", content, re.S)
            try:
                data = json.loads(m.group(0)) if m else {}
            except ValueError:
                data = {}
            action = str(data.get("action") or "")
            args = data.get("args") if isinstance(data.get("args"), dict) else {}
            if action == "unknown":
                return "unknown", {}
            if action in allowed(role):
                return action, {k: (str(v)[:80] if v is not None else None) for k, v in args.items()}
            return None
    return None


def route(text: str, role: str) -> tuple[str, dict, str]:
    """(action, args, how: ai / keywords)."""
    got = ai_route(text, role)
    if got is not None and got[0] != "unknown":
        return got[0], got[1], "ai"
    action, args = keyword_route(text, role)
    return action, args, "keywords"
