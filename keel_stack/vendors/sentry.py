"""Sentry Web API client (SaaS or self-hosted). Env: SENTRY_AUTH_TOKEN, SENTRY_ORG, SENTRY_URL."""
from __future__ import annotations

import os
import urllib.parse
from typing import Any

from .http import VendorError, request_json

DEFAULT_URL = "https://sentry.io"
WEBHOOK_ACTION = "sentry.rules.actions.notify_event_service.NotifyEventServiceAction"
FIRST_SEEN_CONDITION = "sentry.rules.conditions.first_seen_event.FirstSeenEventCondition"
RULE_NAME = "keel-stack: new issue -> notify"


def credentials(organization: str = "") -> tuple[str, str, str]:
    """(base_url, token, org) from the environment; org may be overridden by the declaration."""
    return (
        (os.environ.get("SENTRY_URL") or DEFAULT_URL).rstrip("/"),
        os.environ.get("SENTRY_AUTH_TOKEN", "").strip(),
        (organization or os.environ.get("SENTRY_ORG", "")).strip(),
    )


def relay_webhook_url(relay_url: str) -> str:
    return relay_url.rstrip("/") + "/webhook/sentry"


class SentryClient:
    def __init__(self, base_url: str, token: str, org: str) -> None:
        self.base = base_url.rstrip("/")
        self.token = token
        self.org = org

    def _call(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200, 201, 204)) -> Any:
        status, data = request_json(method, f"{self.base}/api/0{path}", token=self.token, body=body)
        if status in ok:
            return data
        if status == 404:
            return None
        if status in (401, 403):
            raise VendorError(f"Sentry rejected the token for {method} {path} (HTTP {status}); check SENTRY_AUTH_TOKEN scopes", status)
        raise VendorError(f"Sentry {method} {path} returned HTTP {status}", status)

    def _p(self, slug: str) -> str:
        return f"/projects/{urllib.parse.quote(self.org)}/{urllib.parse.quote(slug)}"

    # --- reads -------------------------------------------------------------
    def project(self, slug: str) -> dict[str, Any] | None:
        return self._call("GET", f"{self._p(slug)}/")

    def keys(self, slug: str) -> list[dict[str, Any]]:
        return self._call("GET", f"{self._p(slug)}/keys/") or []

    def rules(self, slug: str) -> list[dict[str, Any]]:
        return self._call("GET", f"{self._p(slug)}/rules/") or []

    def webhooks_plugin(self, slug: str) -> dict[str, Any] | None:
        return self._call("GET", f"{self._p(slug)}/plugins/webhooks/")

    def releases(self, project_id: str | int) -> list[dict[str, Any]]:
        path = f"/organizations/{urllib.parse.quote(self.org)}/releases/?project={project_id}&per_page=1"
        return self._call("GET", path) or []

    def event(self, slug: str, event_id: str) -> dict[str, Any] | None:
        return self._call("GET", f"{self._p(slug)}/events/{event_id}/")

    # --- writes (only used by `keel-stack setup --apply` / `verify --yes`) --
    def create_project(self, team: str, name: str, slug: str, platform: str = "other") -> dict[str, Any]:
        path = f"/teams/{urllib.parse.quote(self.org)}/{urllib.parse.quote(team)}/projects/"
        data = self._call("POST", path, {"name": name, "slug": slug, "platform": platform})
        if data is None:
            raise VendorError(f"Sentry team {team!r} not found in organization {self.org!r}", 404)
        return data

    def enable_webhooks(self, slug: str, url: str) -> None:
        self._call("POST", f"{self._p(slug)}/plugins/webhooks/")  # enable
        self._call("PUT", f"{self._p(slug)}/plugins/webhooks/", {"urls": url})

    def create_rule(self, slug: str) -> dict[str, Any]:
        body = {
            "name": RULE_NAME,
            "actionMatch": "any",
            "filterMatch": "all",
            "frequency": 30,
            "conditions": [{"id": FIRST_SEEN_CONDITION}],
            "filters": [],
            "actions": [{"id": WEBHOOK_ACTION, "service": "webhooks"}],
        }
        return self._call("POST", f"{self._p(slug)}/rules/", body)


def plugin_urls(plugin: dict[str, Any] | None) -> list[str]:
    if not plugin:
        return []
    for item in plugin.get("config") or []:
        if item.get("name") == "urls":
            return [u.strip() for u in str(item.get("value") or "").split() if u.strip()]
    return []


def has_webhook_rule(rules: list[dict[str, Any]]) -> bool:
    return any(
        a.get("id") == WEBHOOK_ACTION and a.get("service") == "webhooks"
        for r in rules
        for a in r.get("actions") or []
    )


def alert_path_status(client: SentryClient, slug: str, relay_url: str) -> tuple[bool, bool, str]:
    """(plugin_ok, rule_ok, detail) for the Sentry -> relay webhook path."""
    plugin = client.webhooks_plugin(slug)
    target = relay_webhook_url(relay_url) if relay_url else ""
    urls = plugin_urls(plugin)
    plugin_ok = bool(plugin and plugin.get("enabled")) and (any(u.startswith(target) for u in urls) if target else bool(urls))
    rule_ok = has_webhook_rule(client.rules(slug))
    return plugin_ok, rule_ok, ", ".join(urls) if urls else "no webhook URL configured"
