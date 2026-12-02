"""Telegram Mini App sign-in (02.12.2026): the work pages open from OMAI's bot inside Telegram, and Telegram hands the
page signed data about who opened it (``Telegram.WebApp.initData``). The server checks the signature with the bot's
token (https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app) and issues a short session —
no login, no PIN. A page opened outside Telegram (a plain browser) has no such data and shows how to open it instead.

Note: Telegram gives this data to pages opened from the bot's menu button or an inline button under a message, not
from a reply-keyboard button — so OMAI's work page is always offered as one of those.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

MAX_AGE = 24 * 3600   # signed data older than this is refused (a copied link can't be reused for long)


def verify(init_data: str, bot_token: str, now: float | None = None) -> dict | None:
    """The Telegram user (``{"id": …, "first_name": …}``) if ``init_data`` is genuine and fresh, else None."""
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
    except ValueError:
        return None
    given = pairs.pop("hash", "")
    if not given:
        return None
    check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, check.encode(), hashlib.sha256).hexdigest(), given):
        return None
    try:
        auth_date = int(pairs.get("auth_date", "0"))
        user = json.loads(pairs.get("user", "{}"))
    except ValueError:
        return None
    if not isinstance(user, dict) or not user.get("id") or (now or time.time()) - auth_date > MAX_AGE:
        return None
    return user


def sign(fields: dict[str, str], bot_token: str) -> str:
    """Build signed init data — for tests (the real thing comes from Telegram)."""
    from urllib.parse import urlencode

    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    return urlencode({**fields, "hash": hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()})
