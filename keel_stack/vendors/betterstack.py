"""Better Stack Uptime API client. Env: BETTERSTACK_API_TOKEN, BETTERSTACK_API_URL."""
from __future__ import annotations

from typing import Any

from .. import credentials as creds
from .http import VendorError, request_json

DEFAULT_URL = "https://uptime.betterstack.com"


def credentials() -> tuple[str, str]:
    return (
        (creds.lookup("betterstack", "url") or DEFAULT_URL).rstrip("/"),
        creds.lookup("betterstack", "token"),
    )


def normalize_url(url: str) -> str:
    return url.strip().rstrip("/").lower()


class BetterStackClient:
    def __init__(self, base_url: str, token: str) -> None:
        self.base = base_url.rstrip("/")
        self.token = token
        self._cache: dict[str, list[dict[str, Any]]] = {}

    def _list(self, path: str) -> list[dict[str, Any]]:
        if path in self._cache:
            return self._cache[path]
        out: list[dict[str, Any]] = []
        url: str | None = f"{self.base}{path}"
        pages = 0
        while url and pages < 50:
            status, data = request_json("GET", url, token=self.token)
            if status in (401, 403):
                raise VendorError(f"Better Stack rejected the token (HTTP {status}); check BETTERSTACK_API_TOKEN", status)
            if status != 200 or not isinstance(data, dict):
                raise VendorError(f"Better Stack GET {path} returned HTTP {status}", status)
            out.extend(data.get("data") or [])
            url = (data.get("pagination") or {}).get("next")
            pages += 1
        self._cache[path] = out
        return out

    def monitors(self) -> list[dict[str, Any]]:
        return self._list("/api/v2/monitors")

    def heartbeats(self) -> list[dict[str, Any]]:
        return self._list("/api/v2/heartbeats")

    def covering_monitor(self, url: str) -> dict[str, Any] | None:
        want = normalize_url(url)
        for m in self.monitors():
            attrs = m.get("attributes") or {}
            if normalize_url(str(attrs.get("url") or "")) == want:
                return m
        return None

    def heartbeat_named(self, name: str) -> dict[str, Any] | None:
        for h in self.heartbeats():
            if str((h.get("attributes") or {}).get("name") or "") == name:
                return h
        return None

    # --- writes (only used by `keel-stack verify --yes`) --------------------
    def create_incident(self, summary: str, description: str) -> dict[str, Any]:
        status, data = request_json(
            "POST",
            f"{self.base}/api/v2/incidents",
            token=self.token,
            body={"summary": summary, "description": description, "email": False, "sms": False, "call": False, "push": True},
        )
        if status not in (200, 201) or not isinstance(data, dict):
            raise VendorError(f"Better Stack POST /api/v2/incidents returned HTTP {status}", status)
        return data.get("data") or {}

    def resolve_incident(self, incident_id: str) -> None:
        status, _ = request_json("POST", f"{self.base}/api/v2/incidents/{incident_id}/resolve", token=self.token, body={})
        if status not in (200, 201, 204):
            raise VendorError(f"Better Stack resolve incident returned HTTP {status}", status)
