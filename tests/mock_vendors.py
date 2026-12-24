"""In-process mock of the Sentry, Better Stack and Feishu APIs used by keel-stack.

Tests point the real clients at it via SENTRY_URL / BETTERSTACK_API_URL and a
local Feishu webhook URL. No external service is ever called.
"""
from __future__ import annotations

import http.server
import json
import threading
import urllib.parse
import urllib.request
from typing import Any

SENTRY_TOKEN = "sntrys_test_token_DO_NOT_LEAK"
BETTERSTACK_TOKEN = "bs_test_token_DO_NOT_LEAK"
WEBHOOK_ACTION = "sentry.rules.actions.notify_event_service.NotifyEventServiceAction"


class MockState:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []  # (method, path, body)
        self.sentry_projects: dict[str, dict[str, Any]] = {}
        self.sentry_rules: dict[str, list[dict[str, Any]]] = {}
        self.sentry_plugins: dict[str, dict[str, Any]] = {}
        self.sentry_releases: dict[str, list[dict[str, Any]]] = {}
        self.sentry_events: dict[str, dict[str, Any]] = {}  # event_id -> event
        self.sentry_teams: set[str] = {"backend"}
        self.sentry_tag_values: dict[tuple[str, str], list[str]] = {}  # (project, tag key) -> values seen
        self.monitors: list[dict[str, Any]] = []
        self.heartbeats: list[dict[str, Any]] = []
        self.incidents: dict[str, dict[str, Any]] = {}
        self.feishu_messages: list[dict[str, Any]] = []
        self.reject_tokens = False

    def add_project(self, slug: str, pid: str, first_event: bool = True, with_alert_path: str = "") -> None:
        self.sentry_projects[slug] = {
            "id": pid,
            "slug": slug,
            "name": slug,
            "firstEvent": "2026-12-01T00:00:00Z" if first_event else None,
            "keys": [{"isActive": True, "dsn": {"public": f"http://pub{pid}@SENTRY_HOST/{pid}"}}],
        }
        self.sentry_rules[slug] = []
        self.sentry_plugins[slug] = {"enabled": False, "config": [{"name": "urls", "value": ""}]}
        self.sentry_releases[pid] = []
        if with_alert_path:
            self.sentry_plugins[slug] = {"enabled": True, "config": [{"name": "urls", "value": with_alert_path}]}
            self.sentry_rules[slug] = [{"name": "existing", "actions": [{"id": WEBHOOK_ACTION, "service": "webhooks"}]}]

    def writes(self) -> list[tuple[str, str, Any]]:
        return [c for c in self.calls if c[0] != "GET"]


def fire_rules(state: MockState, slug: str, eid: str, event: dict[str, Any], base: str) -> None:
    """Like Sentry: a new issue with a webhook rule + enabled plugin POSTs to the plugin URLs."""
    plugin = state.sentry_plugins.get(slug) or {}
    has_rule = any(
        a.get("id") == WEBHOOK_ACTION for r in state.sentry_rules.get(slug, []) for a in r.get("actions") or []
    )
    if not (plugin.get("enabled") and has_rule):
        return
    urls = str((plugin.get("config") or [{}])[0].get("value") or "").split()
    message = ((event.get("message") or {}).get("formatted")) or "issue"
    payload = {
        "id": "4242",
        "project": slug,
        "project_slug": slug,
        "project_name": slug,
        "level": event.get("level", "error"),
        "culprit": event.get("logger", ""),
        "message": message,
        "url": f"{base}/organizations/acme/issues/4242/",
        "event": {"event_id": eid, "title": message, "level": event.get("level", "error"), "tags": [["environment", event.get("environment", "")]]},
    }
    for url in urls:
        req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass
        state.calls.append(("WEBHOOK", url, payload))


def start(state: MockState) -> tuple[http.server.ThreadingHTTPServer, str]:
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_: Any) -> None:
            pass

        def _send(self, code: int, body: Any = None) -> None:
            raw = b"" if body is None else json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _body(self) -> Any:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                return json.loads(raw) if raw else None
            except json.JSONDecodeError:
                return raw.decode("utf-8", "replace")

        def _auth(self, token: str) -> bool:
            return not state.reject_tokens and self.headers.get("Authorization") == f"Bearer {token}"

        def _route(self, method: str) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            path, query = parsed.path, urllib.parse.parse_qs(parsed.query)
            body = self._body() if method in ("POST", "PUT", "PATCH") else None
            state.calls.append((method, self.path, body))
            base = f"http://{self.headers.get('Host')}"

            # ---- Feishu bot webhook --------------------------------------
            if path.startswith("/open-apis/bot/v2/hook/"):
                state.feishu_messages.append(body)
                return self._send(200, {"code": 0, "msg": "success"})

            # ---- Sentry ingest (envelope) --------------------------------
            if path.startswith("/api/") and path.endswith("/envelope/"):
                if "sentry_key=" not in (self.headers.get("X-Sentry-Auth") or ""):
                    return self._send(401, {"detail": "missing auth"})
                lines_ = str(body).split("\n")
                header = json.loads(lines_[0]) if isinstance(body, str) else {}
                event = json.loads(lines_[2]) if isinstance(body, str) and len(lines_) > 2 else {}
                eid = header.get("event_id", "")
                state.sentry_events[eid] = {"eventID": eid}
                pid = path.split("/")[2]
                slug = next((sl for sl, pr in state.sentry_projects.items() if pr["id"] == pid), "")
                if slug:
                    state.sentry_projects[slug]["firstEvent"] = state.sentry_projects[slug]["firstEvent"] or "now"
                    threading.Thread(target=fire_rules, args=(state, slug, eid, event, base), daemon=True).start()
                return self._send(200, {"id": eid})

            # ---- Sentry web API ------------------------------------------
            if path.startswith("/api/0/"):
                if not self._auth(SENTRY_TOKEN):
                    return self._send(401, {"detail": "Invalid token"})
                parts = [p for p in path[len("/api/0/"):].split("/") if p]
                if parts[0] == "projects" and len(parts) >= 3:
                    slug = parts[2]
                    proj = state.sentry_projects.get(slug)
                    if proj is None:
                        return self._send(404, {"detail": "not found"})
                    rest = parts[3:]
                    if not rest:
                        pub = {k: v for k, v in proj.items() if k != "keys"}
                        return self._send(200, pub)
                    if rest == ["keys"]:
                        keys = [
                            {**k, "dsn": {"public": k["dsn"]["public"].replace("SENTRY_HOST", self.headers.get("Host"))}}
                            for k in proj["keys"]
                        ]
                        return self._send(200, keys)
                    if rest == ["rules"]:
                        if method == "POST":
                            rule = {"id": str(1000 + len(state.calls)), **body}
                            state.sentry_rules[slug].append(rule)
                            return self._send(201, rule)
                        return self._send(200, state.sentry_rules[slug])
                    if rest[0] == "rules" and len(rest) == 2:
                        idx = next((i for i, r in enumerate(state.sentry_rules[slug]) if str(r.get("id")) == rest[1]), None)
                        if idx is None:
                            return self._send(404, {"detail": "not found"})
                        if method == "PUT":
                            state.sentry_rules[slug][idx] = {"id": rest[1], **body}
                            return self._send(200, state.sentry_rules[slug][idx])
                        if method == "DELETE":
                            state.sentry_rules[slug].pop(idx)
                            return self._send(202)
                        return self._send(200, state.sentry_rules[slug][idx])
                    if rest == ["plugins", "webhooks"]:
                        plug = state.sentry_plugins[slug]
                        if method == "POST":
                            plug["enabled"] = True
                            return self._send(201, plug)
                        if method == "PUT":
                            plug["config"] = [{"name": "urls", "value": body.get("urls", "")}]
                            return self._send(200, plug)
                        return self._send(200, plug)
                    if rest[0] == "tags" and len(rest) == 3 and rest[2] == "values":
                        return self._send(200, [{"key": rest[1], "value": v, "count": 1} for v in state.sentry_tag_values.get((slug, rest[1]), [])])
                    if rest[0] == "events" and len(rest) == 2:
                        ev = state.sentry_events.get(rest[1])
                        return self._send(200, ev) if ev else self._send(404, {"detail": "not found"})
                if parts[0] == "teams" and len(parts) == 4 and parts[3] == "projects" and method == "POST":
                    if parts[2] not in state.sentry_teams:
                        return self._send(404, {"detail": "team not found"})
                    pid = str(100 + len(state.sentry_projects))
                    state.add_project(body["slug"], pid, first_event=False)
                    return self._send(201, {"id": pid, "slug": body["slug"]})
                if parts[0] == "organizations" and parts[2:] == ["releases"]:
                    return self._send(200, state.sentry_releases.get(query.get("project", [""])[0], []))
                return self._send(404, {"detail": "unknown"})

            # ---- Better Stack Uptime -------------------------------------
            if path.startswith("/api/v2/"):
                if not self._auth(BETTERSTACK_TOKEN):
                    return self._send(401, {"errors": "Invalid Team API token"})
                if path == "/api/v2/monitors" and method == "GET":
                    page = int(query.get("page", ["1"])[0])
                    items = state.monitors[(page - 1) * 2: page * 2]  # 2 per page to exercise pagination
                    nxt = f"{base}/api/v2/monitors?page={page + 1}" if page * 2 < len(state.monitors) else None
                    return self._send(200, {"data": items, "pagination": {"next": nxt}})
                for coll, items in (("monitors", state.monitors), ("heartbeats", state.heartbeats)):
                    if path == f"/api/v2/{coll}" and method == "POST":
                        item = {"id": f"{coll[:-1]}-{len(state.calls)}", "type": coll[:-1], "attributes": {**body, "paused": False, "status": "pending"}}
                        items.append(item)
                        return self._send(201, {"data": item})
                    if path.startswith(f"/api/v2/{coll}/") and method in ("PATCH", "DELETE"):
                        iid = path.split("/")[4]
                        idx = next((i for i, it in enumerate(items) if str(it["id"]) == iid), None)
                        if idx is None:
                            return self._send(404, {"errors": "not found"})
                        if method == "DELETE":
                            items.pop(idx)
                            return self._send(204)
                        items[idx]["attributes"].update(body)
                        return self._send(200, {"data": items[idx]})
                if path == "/api/v2/heartbeats":
                    return self._send(200, {"data": state.heartbeats, "pagination": {"next": None}})
                if path == "/api/v2/incidents" and method == "POST":
                    iid = str(500 + len(state.incidents))
                    state.incidents[iid] = {"id": iid, "attributes": {**body, "resolved_at": None}}
                    return self._send(201, {"data": state.incidents[iid]})
                if path.startswith("/api/v2/incidents/") and path.endswith("/resolve") and method == "POST":
                    iid = path.split("/")[4]
                    state.incidents[iid]["attributes"]["resolved_at"] = "now"
                    return self._send(200, {"data": state.incidents[iid]})
            return self._send(404, {"detail": "unknown"})

        def do_GET(self) -> None:
            self._route("GET")

        def do_POST(self) -> None:
            self._route("POST")

        def do_PUT(self) -> None:
            self._route("PUT")

        def do_PATCH(self) -> None:
            self._route("PATCH")

        def do_DELETE(self) -> None:
            self._route("DELETE")

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def monitor(url: str, paused: bool = False) -> dict[str, Any]:
    return {"id": url, "type": "monitor", "attributes": {"url": url, "monitor_type": "status", "paused": paused}}


def heartbeat(name: str, paused: bool = False) -> dict[str, Any]:
    return {"id": name, "type": "heartbeat", "attributes": {"name": name, "paused": paused}}
