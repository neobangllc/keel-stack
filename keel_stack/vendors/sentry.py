"""Sentry Web API client (SaaS or self-hosted). Env: SENTRY_AUTH_TOKEN, SENTRY_ORG, SENTRY_URL."""
from __future__ import annotations

import urllib.error
import urllib.parse
from typing import Any

from .. import credentials as creds
from .http import VendorError, request_json

DEFAULT_URL = "https://sentry.io"
WEBHOOK_ACTION = "sentry.rules.actions.notify_event_service.NotifyEventServiceAction"
FIRST_SEEN_CONDITION = "sentry.rules.conditions.first_seen_event.FirstSeenEventCondition"
TAGGED_EVENT_FILTER = "sentry.rules.filters.tagged_event.TaggedEventFilter"
RULE_NAME = "keel-stack: new issue -> notify"


def credentials(organization: str = "") -> tuple[str, str, str]:
    """(base_url, token, org) from the environment / .env; org may be overridden by the declaration."""
    return (
        (creds.lookup("sentry", "url") or DEFAULT_URL).rstrip("/"),
        creds.lookup("sentry", "token"),
        (organization or creds.lookup("sentry", "org")).strip(),
    )


def relay_webhook_url(relay_url: str) -> str:
    return relay_url.rstrip("/") + "/webhook/sentry"


class SentryClient:
    def __init__(self, base_url: str, token: str, org: str) -> None:
        self.base = base_url.rstrip("/")
        self.token = token
        self.org = org

    def _call(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200, 201, 202, 204)) -> Any:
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

    def tag_values(self, slug: str, key: str) -> list[str]:
        """Values seen for tag `key` in the project (empty when the tag was never sent)."""
        data = self._call("GET", f"{self._p(slug)}/tags/{urllib.parse.quote(key)}/values/") or []
        return [str(v.get("value")) for v in data if isinstance(v, dict) and v.get("value") is not None]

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

    def create_rule(self, slug: str, tag: tuple[str, str] | None = None) -> dict[str, Any]:
        return self._call("POST", f"{self._p(slug)}/rules/", rule_body(tag))

    def update_rule(self, slug: str, rule_id: str, tag: tuple[str, str] | None = None) -> dict[str, Any]:
        return self._call("PUT", f"{self._p(slug)}/rules/{urllib.parse.quote(str(rule_id))}/", rule_body(tag))

    def delete_rule(self, slug: str, rule_id: str) -> None:
        self._call("DELETE", f"{self._p(slug)}/rules/{urllib.parse.quote(str(rule_id))}/")


def plugin_urls(plugin: dict[str, Any] | None) -> list[str]:
    if not plugin:
        return []
    for item in plugin.get("config") or []:
        if item.get("name") == "urls":
            return [u.strip() for u in str(item.get("value") or "").split() if u.strip()]
    return []


def rule_name(tag: tuple[str, str] | None = None) -> str:
    return RULE_NAME + (f" [{tag[0]}={tag[1]}]" if tag else "")


def rule_body(tag: tuple[str, str] | None = None) -> dict[str, Any]:
    """New-issue rule that calls the WebHooks plugin; with a tag, only for events carrying it."""
    return {
        "name": rule_name(tag),
        "actionMatch": "any",
        "filterMatch": "all",
        "frequency": 30,
        "conditions": [{"id": FIRST_SEEN_CONDITION}],
        "filters": [{"id": TAGGED_EVENT_FILTER, "key": tag[0], "match": "eq", "value": tag[1]}] if tag else [],
        "actions": [{"id": WEBHOOK_ACTION, "service": "webhooks"}],
    }


def _rule_tag_ok(rule: dict[str, Any], tag: tuple[str, str] | None) -> bool:
    if tag is None:
        # An untagged service needs a rule for every new issue, not one narrowed to another service's tag.
        return not any(f.get("id") == TAGGED_EVENT_FILTER for f in rule.get("filters") or [])
    return any(
        f.get("id") == TAGGED_EVENT_FILTER and f.get("key") == tag[0] and f.get("value") == tag[1] and f.get("match", "eq") == "eq"
        for f in rule.get("filters") or []
    )


def has_webhook_rule(rules: list[dict[str, Any]], tag: tuple[str, str] | None = None) -> bool:
    """A rule that calls the webhooks plugin (and, with a tag, filters on it)."""
    return any(
        a.get("id") == WEBHOOK_ACTION and a.get("service") == "webhooks" and _rule_tag_ok(r, tag)
        for r in rules
        for a in r.get("actions") or []
    )


def alert_path_status(client: SentryClient, slug: str, relay_url: str, tag: tuple[str, str] | None = None) -> tuple[bool, bool, str]:
    """(plugin_ok, rule_ok, detail) for the Sentry -> relay webhook path."""
    plugin = client.webhooks_plugin(slug)
    target = relay_webhook_url(relay_url) if relay_url else ""
    urls = plugin_urls(plugin)
    plugin_ok = bool(plugin and plugin.get("enabled")) and (any(u.startswith(target) for u in urls) if target else bool(urls))
    rule_ok = has_webhook_rule(client.rules(slug), tag)
    return plugin_ok, rule_ok, ", ".join(mask_url(u) for u in urls) if urls else "no webhook URL configured"


def mask_url(url: str) -> str:
    """Drop the query string (it may carry the relay token) before showing a URL."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")) + ("?…" if parts.query else "")


def parse_dsn(dsn: str) -> tuple[str, str, str]:
    """(ingest_base_url, public_key, project_id) from a Sentry DSN."""
    parts = urllib.parse.urlsplit(dsn.strip())
    if not parts.scheme or not parts.username or not parts.path.strip("/"):
        raise VendorError("SENTRY_DSN is not a valid DSN")
    path = parts.path.rstrip("/")
    prefix, _, project_id = path.rpartition("/")
    host = parts.hostname or ""
    netloc = host + (f":{parts.port}" if parts.port else "")
    return f"{parts.scheme}://{netloc}{prefix}", parts.username, project_id


def send_test_event(dsn: str, message: str, service: str, extra_tags: dict[str, str] | None = None) -> str:
    """Send one error event through the envelope endpoint. Returns the event id."""
    import datetime
    import json
    import urllib.request
    import uuid

    base, key, project_id = parse_dsn(dsn)
    event_id = uuid.uuid4().hex
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    event = {
        "event_id": event_id,
        "timestamp": now,
        "platform": "other",
        "level": "error",
        "logger": "keel-stack.verify",
        "message": {"formatted": message},
        "fingerprint": [message],  # unique message -> new issue -> "first seen" alert rule fires
        "environment": "keel-stack-verify",
        "tags": {"keel_stack_verify": "1", "service": service, **(extra_tags or {})},
    }
    envelope = "\n".join(
        [json.dumps({"event_id": event_id, "sent_at": now}), json.dumps({"type": "event"}), json.dumps(event)]
    ) + "\n"
    req = urllib.request.Request(
        f"{base}/api/{project_id}/envelope/",
        data=envelope.encode("utf-8"),
        headers={
            "Content-Type": "application/x-sentry-envelope",
            "X-Sentry-Auth": f"Sentry sentry_version=7, sentry_client=keel-stack/1, sentry_key={key}",
            "User-Agent": "keel-stack/verify",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            status = resp.getcode()
    except urllib.error.HTTPError as exc:
        status = exc.code
    except Exception as exc:
        raise VendorError(f"cannot reach Sentry ingest: {exc.__class__.__name__}") from None
    if status != 200:
        raise VendorError(f"Sentry ingest rejected the test event (HTTP {status})", status)
    return event_id


def dsn_from_api(client: "SentryClient", slug: str) -> str:
    for k in client.keys(slug):
        if k.get("isActive", True):
            return str((k.get("dsn") or {}).get("public") or "")
    return ""
