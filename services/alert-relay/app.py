#!/usr/bin/env python3
"""keel-stack alert-relay: lightweight stdlib alert router & reliable notifier.

Receives Alertmanager and Grafana Unified Alerting webhooks, routes by severity
and domain route, enriches cards with 5-minute Grafana/Loki/Tempo deep links
and Runbook links, and delivers reliably (Feishu HMAC-SHA256 + strict code==0
receipt verification + exponential backoff retry + fallback failover).
Also provides bidirectional Dead-Man's-Switch (/healthz + optional outbound ping).
"""
from __future__ import annotations

import collections
import datetime
import hmac
import http.server
import json
import os
import pathlib
import re
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

# Payload building, receipt validation and retry/fallback delivery live in one
# place, keel_stack/notify.py, shared with `keel-stack notify-test`.
# `keel-stack sync` copies it next to this file as keel_notify.py for the image.
try:
    import keel_notify as notify  # container / rendered build context
except ImportError:  # running from a repo checkout (tests, local dev)
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
    from keel_stack import notify

START_TIME = time.time()
METRICS_LOCK = threading.Lock()
DELIVERY_COUNTS: dict[tuple[str, str, str], int] = {}
DEADMAN_COUNTS: dict[str, int] = {"ok": 0, "failed": 0}
# Alertmanager/Grafana batches are a few KB; cap bodies so a bad client can't exhaust memory.
MAX_BODY_BYTES = int(os.environ.get("ALERT_RELAY_MAX_BODY_BYTES", str(1024 * 1024)))

DEFAULT_ROUTES = {
    "p0_prod": "ALERT_WEBHOOK_P0_PROD",
    "p1_ops": "ALERT_WEBHOOK_P1_OPS",
    "release_git": "ALERT_WEBHOOK_RELEASE_GIT",
    "data_pipeline": "ALERT_WEBHOOK_DATA_PIPELINE",
    "db_errors": "ALERT_WEBHOOK_DB_ERRORS",
    "ext_api": "ALERT_WEBHOOK_EXT_API",
    "heartbeat": "ALERT_WEBHOOK_HEARTBEAT",
}


def load_config() -> dict[str, Any]:
    cfg_path = os.environ.get("ALERT_RELAY_CONFIG", "/etc/alert-relay/config.json")
    base: dict[str, Any] = {
        "stack_name": "keel-stack",
        "provider": "feishu",
        "retries": 3,
        "retry_delay_seconds": 2.0,
        "routes": dict(DEFAULT_ROUTES),
        "default_runbook_url": "",
        "service_runbooks": {},
        "service_routes": {},
        "sentry_service_tags": {},
        "sentry_project_services": {},
        "public_grafana_url": "http://127.0.0.1:3000",
        "has_loki": True,
        "has_tempo": False,
        "deadman": {
            "enabled": True,
            "heartbeat_url": "",
            "interval_seconds": 300,
        },
    }
    if cfg_path and os.path.isfile(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            base.update(loaded)
    return base


def parse_iso_timestamp(ts_str: str) -> float:
    if not ts_str or ts_str.startswith("0001-01-01"):
        return time.time()
    try:
        cleaned = ts_str.strip()
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        return datetime.datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return time.time()


def normalize_severity(raw: str) -> str:
    val = (raw or "").strip().upper()
    if val in ("P0", "CRITICAL", "PAGE"):
        return "P0"
    if val in ("P1", "WARNING", "WARN", "HIGH"):
        return "P1"
    return "P2"


def deliver_reliable(
    cfg: dict[str, Any],
    route_name: str,
    title: str,
    message: str,
    severity: str,
    status: str,
    links: dict[str, str],
    meta: dict[str, Any],
) -> dict[str, Any]:
    routes = cfg.get("routes") or DEFAULT_ROUTES
    env_var = routes.get(route_name, "")
    primary = (os.environ.get(env_var, "").strip() if env_var else "") or os.environ.get("ALERT_WEBHOOK_URL", "").strip()
    res = notify.send_reliable(
        provider=str(cfg.get("provider") or "feishu"),
        primary_url=primary,
        fallback_url=os.environ.get("ALERT_WEBHOOK_FALLBACK", ""),
        sign_secret=os.environ.get("FEISHU_SIGN_SECRET", ""),
        title=title,
        message=message,
        severity=severity,
        event=f"alert.{status}",
        color=notify.severity_color(severity, status),
        links=links,
        meta={**meta, "status": status},
        retries=int(cfg.get("retries", 3)),
        retry_delay=float(cfg.get("retry_delay_seconds", 2.0)),
        routing_key=os.environ.get("PAGERDUTY_ROUTING_KEY", ""),
        user_agent="keel-stack-alert-relay/1",
    )
    if res["attempts"]:
        with METRICS_LOCK:
            key = (route_name, severity, "delivered" if res["delivered"] else "failed")
            DELIVERY_COUNTS[key] = DELIVERY_COUNTS.get(key, 0) + 1
    res.update({"route": route_name, "severity": severity})
    return res


def process_webhook(cfg: dict[str, Any], source: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    alerts = payload.get("alerts")
    if not isinstance(alerts, list) or not alerts:
        # Handle single flat alert or Grafana test ping
        alerts = [
            {
                "status": payload.get("status", "firing"),
                "labels": payload.get("commonLabels") or {"alertname": payload.get("title", "Alert"), "severity": "P1"},
                "annotations": payload.get("commonAnnotations") or {"summary": payload.get("message", "Alert triggered")},
                "startsAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
        ]

    # Group alerts by (route, severity, status, service)
    grouped: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for a in alerts:
        if not isinstance(a, dict):
            continue
        labels = a.get("labels") or {}
        status = str(a.get("status") or payload.get("status") or "firing").lower()
        sev = normalize_severity(str(labels.get("severity") or "P1"))
        service = str(labels.get("service") or labels.get("job") or labels.get("container") or "")
        explicit_route = str(labels.get("route") or "").strip()
        if explicit_route:
            route = explicit_route
        elif service and service in (cfg.get("service_routes") or {}):
            route = str(cfg["service_routes"][service])
        else:
            route = "p0_prod" if sev == "P0" else "p1_ops"
        grouped.setdefault((route, sev, status, service), []).append(a)

    results: list[dict[str, Any]] = []
    for (route, sev, status, service), group_alerts in grouped.items():
        first = group_alerts[0]
        first_labels = first.get("labels") or {}
        first_ann = first.get("annotations") or {}
        alertname = str(first_labels.get("alertname") or "Alert")
        trace_id = str(first_labels.get("trace_id") or first_ann.get("trace_id") or "")
        center_ts = parse_iso_timestamp(str(first.get("startsAt") or ""))

        runbook = (
            str(first_ann.get("runbook_url") or "").strip()
            or str((cfg.get("service_runbooks") or {}).get(service, "")).strip()
            or str(cfg.get("default_runbook_url") or "").strip()
        )
        links = notify.build_observability_links(
            grafana_url=str(cfg.get("public_grafana_url") or "http://127.0.0.1:3000"),
            service=service,
            trace_id=trace_id,
            center_ts=center_ts,
            window_minutes=5,
            runbook_url=runbook,
            has_loki=bool(cfg.get("has_loki", True)),
            has_tempo=bool(cfg.get("has_tempo", False)),
        )

        tag = "RESOLVED" if status == "resolved" else sev
        count_suffix = f" (+{len(group_alerts) - 1} more)" if len(group_alerts) > 1 else ""
        svc_part = f" [{service}]" if service else ""
        title = f"[{tag}]{svc_part} {alertname}{count_suffix}"

        lines = [
            f"**Source**: `{source}` | **Route**: `{route}` | **Status**: `{status.upper()}`",
        ]
        if service:
            lines.append(f"**Service**: `{service}`")
        for idx, item in enumerate(group_alerts[:5], start=1):
            ann = item.get("annotations") or {}
            lbl = item.get("labels") or {}
            summary = ann.get("summary") or lbl.get("alertname") or "Alert"
            desc = ann.get("description") or ""
            inst = lbl.get("instance") or lbl.get("name") or ""
            inst_str = f" (`{inst}`)" if inst else ""
            lines.append(f"{idx}. **{summary}**{inst_str}" + (f"\n   {desc}" if desc else ""))
        if len(group_alerts) > 5:
            lines.append(f"... and {len(group_alerts) - 5} additional grouped alert(s).")

        res = deliver_reliable(
            cfg=cfg,
            route_name=route,
            title=title,
            message="\n".join(lines),
            severity=sev,
            status=status,
            links=links,
            meta={
                "source": source,
                "service": service,
                "alertname": alertname,
                "status": status,
                "dedup_key": f"{cfg.get('stack_name', 'keel-stack')}-{alertname}-{service}",
            },
        )
        res["links"] = links
        results.append(res)
    return results


# Recent Sentry webhook outcomes, keyed by event id, so `keel-stack verify` can
# confirm the Sentry -> relay -> notify path end to end. Bounded; holds no secrets.
SENTRY_SEEN: "collections.OrderedDict[str, dict[str, Any]]" = collections.OrderedDict()
SENTRY_SEEN_MAX = 500
_SENTRY_LEVELS = {"fatal": "P0", "error": "P1", "warning": "P2", "info": "P2", "debug": "P2"}


def process_sentry_webhook(cfg: dict[str, Any], payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Sentry (legacy WebHooks plugin) issue alert -> notify card via the shared notifier."""
    event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    project = str(payload.get("project_slug") or payload.get("project") or "")
    tags = {str(t[0]): str(t[1]) for t in event.get("tags") or [] if isinstance(t, (list, tuple)) and len(t) == 2}
    # Which service is this? A shared project names it with a tag (sentry_service_tags);
    # a project used by one service maps to it; otherwise the project slug is the name.
    tag_key = str((cfg.get("sentry_service_tags") or {}).get(project) or "")
    service = (tags.get(tag_key) if tag_key else "") or str((cfg.get("sentry_project_services") or {}).get(project) or "") or project
    level = str(payload.get("level") or event.get("level") or "error").lower()
    sev = _SENTRY_LEVELS.get(level, "P1")
    route = str((cfg.get("service_routes") or {}).get(service) or ("p0_prod" if sev == "P0" else "p1_ops"))
    title_text = str(event.get("title") or payload.get("message") or "Sentry issue")
    lines = [f"**Source**: `sentry` | **Route**: `{route}` | **Level**: `{level}`"]
    if service:
        lines.append(f"**Service**: `{service}`" + (f" (Sentry project `{project}`)" if project and project != service else ""))
    if payload.get("culprit"):
        lines.append(f"**Culprit**: `{payload['culprit']}`")
    if tags.get("environment"):
        lines.append(f"**Environment**: `{tags['environment']}`")
    if tags.get("release"):
        lines.append(f"**Release**: `{tags['release']}`")
    links: dict[str, str] = {}
    if payload.get("url"):
        links["issue"] = str(payload["url"])
    runbook = str((cfg.get("service_runbooks") or {}).get(service, "") or cfg.get("default_runbook_url") or "").strip()
    if runbook:
        links["runbook"] = runbook
    res = deliver_reliable(
        cfg=cfg,
        route_name=route,
        title=f"[{sev}] [{service}] Sentry: {title_text}"[:200],
        message="\n".join(lines),
        severity=sev,
        status="firing",
        links=links,
        meta={"source": "sentry", "service": service, "alertname": "SentryIssue", "dedup_key": f"sentry-{payload.get('id') or title_text}"},
    )
    res["links"] = links
    event_id = str(event.get("event_id") or "")
    if event_id:
        with METRICS_LOCK:
            SENTRY_SEEN[event_id] = {"received": True, "delivered": bool(res.get("delivered")), "route": route, "service": service}
            while len(SENTRY_SEEN) > SENTRY_SEEN_MAX:
                SENTRY_SEEN.popitem(last=False)
    return [res]


def start_deadman_thread(cfg: dict[str, Any], stop_event: threading.Event) -> None:
    dm = cfg.get("deadman") or {}
    if not dm.get("enabled", True):
        return
    url = os.environ.get("DEADMAN_HEARTBEAT_URL", "").strip() or str(dm.get("heartbeat_url") or "").strip()
    if not url:
        return
    interval = max(15, int(dm.get("interval_seconds", 300)))

    def loop() -> None:
        while not stop_event.is_set():
            try:
                req = urllib.request.Request(
                    url,
                    data=json.dumps({"stack": cfg.get("stack_name", "keel-stack"), "status": "ok"}).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "keel-stack-deadman/1"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    _ = resp.read()
                with METRICS_LOCK:
                    DEADMAN_COUNTS["ok"] += 1
            except Exception:
                with METRICS_LOCK:
                    DEADMAN_COUNTS["failed"] += 1
            stop_event.wait(interval)

    t = threading.Thread(target=loop, name="deadman-heartbeat", daemon=True)
    t.start()


def make_handler(cfg: dict[str, Any]) -> type[http.server.BaseHTTPRequestHandler]:
    # Optional shared secret for the webhook endpoints (off when unset). Senders pass
    # `Authorization: Bearer <token>` (Alertmanager http_config.authorization,
    # Grafana webhook contact point "Authorization header") or, for senders that
    # cannot set headers (Sentry webhooks), a `?token=<token>` query parameter.
    webhook_token = os.environ.get("ALERT_RELAY_WEBHOOK_TOKEN", "").strip()

    def authorized(handler: http.server.BaseHTTPRequestHandler) -> bool:
        if not webhook_token:
            return True
        expected = webhook_token.encode("utf-8")
        header = str(handler.headers.get("Authorization", ""))
        if header.startswith("Bearer ") and hmac.compare_digest(header[len("Bearer "):].encode("utf-8"), expected):
            return True
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query).get("token", [""])[0]
        return bool(query) and hmac.compare_digest(query.encode("utf-8"), expected)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            line = re.sub(r"token=[^&\s\"]+", "token=***", fmt % args)  # never log the shared secret
            sys.stderr.write(f"[alert-relay] {self.address_string()} - {line}\n")

        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path in ("/healthz", "/readyz"):
                with METRICS_LOCK:
                    total = sum(DELIVERY_COUNTS.values())
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": "alert-relay",
                        "stack": cfg.get("stack_name", "keel-stack"),
                        "provider": cfg.get("provider", "feishu"),
                        "uptime_seconds": round(time.time() - START_TIME, 2),
                        "deliveries_processed": total,
                    },
                )
                return

            if path == "/metrics":
                lines = [
                    "# HELP keel_alert_relay_up Alert relay liveness.",
                    "# TYPE keel_alert_relay_up gauge",
                    "keel_alert_relay_up 1",
                    "# HELP keel_alert_relay_deliveries_total Total alert relay delivery outcomes.",
                    "# TYPE keel_alert_relay_deliveries_total counter",
                ]
                with METRICS_LOCK:
                    for (route, sev, st), cnt in sorted(DELIVERY_COUNTS.items()):
                        lines.append(
                            f'keel_alert_relay_deliveries_total{{route="{route}",severity="{sev}",status="{st}"}} {cnt}'
                        )
                    for st, cnt in sorted(DEADMAN_COUNTS.items()):
                        lines.append(f'keel_alert_relay_deadman_pings_total{{status="{st}"}} {cnt}')
                body = ("\n".join(lines) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/verify/sentry/"):
                # `keel-stack verify` asks whether a Sentry test event reached the relay
                # and was delivered. Same auth as the webhooks when a token is configured.
                if not authorized(self):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                with METRICS_LOCK:
                    seen = SENTRY_SEEN.get(path[len("/verify/sentry/"):])
                self._send_json(200, dict(seen) if seen else {"received": False, "delivered": False})
                return

            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path not in ("/webhook/alertmanager", "/webhook/grafana", "/webhook/sentry"):
                self._send_json(404, {"error": "not found"})
                return
            if not authorized(self):
                self._send_json(401, {"error": "unauthorized"})
                return
            source = path.rsplit("/", 1)[1]
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                length = -1
            if length < 0:
                self._send_json(400, {"error": "invalid Content-Length"})
                return
            if length > MAX_BODY_BYTES:
                self._send_json(413, {"error": f"payload exceeds {MAX_BODY_BYTES} bytes"})
                return
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": f"invalid JSON: {exc}"})
                return

            body = payload if isinstance(payload, dict) else {}
            results = process_sentry_webhook(cfg, body) if source == "sentry" else process_webhook(cfg, source, body)
            all_ok = all(r.get("delivered") for r in results) if results else True
            self._send_json(200 if all_ok else 502, {"ok": all_ok, "results": results})

    return Handler


def main() -> int:
    cfg = load_config()
    host = os.environ.get("ALERT_RELAY_HOST", "0.0.0.0")
    port = int(os.environ.get("ALERT_RELAY_PORT", "9095"))
    stop_event = threading.Event()
    start_deadman_thread(cfg, stop_event)

    server = http.server.ThreadingHTTPServer((host, port), make_handler(cfg))

    def _shutdown(_signum: int, _frame: Any) -> None:
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    sys.stderr.write(f"[alert-relay] listening on {host}:{port} (provider={cfg.get('provider')})\n")
    try:
        server.serve_forever()
    finally:
        stop_event.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
