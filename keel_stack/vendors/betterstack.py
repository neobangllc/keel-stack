"""Better Stack Uptime API client. Env: BETTERSTACK_API_TOKEN, BETTERSTACK_API_URL."""
from __future__ import annotations

from typing import Any

from .. import credentials as creds
from .http import VendorError, request_json

DEFAULT_URL = "https://uptime.betterstack.com"
# Name prefix of monitors / heartbeats created by keel-stack (the managed-by marker).
MANAGED_PREFIX = "keel-stack: "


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
        """The heartbeat for a declared name: one named exactly so (made by hand) or "keel-stack: <name>"."""
        found = None
        for h in self.heartbeats():
            hname = str((h.get("attributes") or {}).get("name") or "")
            if hname == name:
                return h
            if hname == MANAGED_PREFIX + name:
                found = h
        return found

    # --- writes (only used by `keel-stack apply` / `verify --yes`) ---------
    def _write(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        status, data = request_json(method, f"{self.base}{path}", token=self.token, body=body)
        if status in (401, 403):
            raise VendorError(f"Better Stack rejected the token (HTTP {status}); check BETTERSTACK_API_TOKEN", status)
        if status not in (200, 201, 204):
            detail = ""
            if isinstance(data, dict) and data.get("errors"):
                detail = f": {str(data['errors'])[:200]}"
            raise VendorError(f"Better Stack {method} {path} returned HTTP {status}{detail}", status)
        self._cache.clear()
        return (data or {}).get("data") or {} if isinstance(data, dict) else {}

    def create_monitor(self, attrs: dict[str, Any]) -> dict[str, Any]:
        return self._write("POST", "/api/v2/monitors", attrs)

    def update_monitor(self, monitor_id: str, attrs: dict[str, Any]) -> dict[str, Any]:
        return self._write("PATCH", f"/api/v2/monitors/{monitor_id}", attrs)

    def delete_monitor(self, monitor_id: str) -> None:
        self._write("DELETE", f"/api/v2/monitors/{monitor_id}")

    def create_heartbeat(self, attrs: dict[str, Any]) -> dict[str, Any]:
        return self._write("POST", "/api/v2/heartbeats", attrs)

    def update_heartbeat(self, heartbeat_id: str, attrs: dict[str, Any]) -> dict[str, Any]:
        return self._write("PATCH", f"/api/v2/heartbeats/{heartbeat_id}", attrs)

    def delete_heartbeat(self, heartbeat_id: str) -> None:
        self._write("DELETE", f"/api/v2/heartbeats/{heartbeat_id}")

    # --- incidents (only used by `keel-stack verify --yes`) -----------------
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
