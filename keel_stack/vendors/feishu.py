"""Feishu / Lark bot webhook helpers. The webhook URL itself is a secret: never print it."""
from __future__ import annotations

import re
from typing import Any

from .. import credentials as creds

_FEISHU_RE = re.compile(r"^https://open\.(feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/[A-Za-z0-9-]+$")


def is_feishu_webhook(url: str) -> bool:
    return bool(_FEISHU_RE.match(url.strip()))


def route_webhook(eff: dict[str, Any], route: str) -> tuple[str, str]:
    """(env var name used, webhook URL) for an alert-relay route, falling back to ALERT_WEBHOOK_URL."""
    env_var = str(((eff.get("notify") or {}).get("routes") or {}).get(route) or "")
    if env_var and creds.env_value(env_var):
        return env_var, creds.env_value(env_var)
    if creds.env_value("ALERT_WEBHOOK_URL"):
        return "ALERT_WEBHOOK_URL", creds.env_value("ALERT_WEBHOOK_URL")
    return env_var or "ALERT_WEBHOOK_URL", ""
