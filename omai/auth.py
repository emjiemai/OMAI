"""Sessions for the work pages: after Telegram's signed Mini App data is checked (``omai/webapp.py``), the page gets a
signed token (12 h) naming the person; every API call carries it and roles are enforced on the server. There are no
logins or PINs (02.12.2026): people are known by their Telegram account, set up in mgmg-agents' Admin Bot."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from omai.config import settings

TTL = 12 * 3600


def _sign(data: bytes) -> str:
    return hmac.new(settings.derived_secret("session").encode(), data, hashlib.sha256).hexdigest()


def issue(user_id: str) -> str:
    body = base64.urlsafe_b64encode(json.dumps({"u": user_id, "e": int(time.time()) + TTL}).encode()).decode()
    return f"{body}.{_sign(body.encode())}"


def verify(token: str) -> str | None:
    try:
        body, sig = token.rsplit(".", 1)
    except ValueError:
        return None
    if not hmac.compare_digest(sig, _sign(body.encode())):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(body))
    except ValueError:
        return None
    return data["u"] if data.get("e", 0) > time.time() else None
