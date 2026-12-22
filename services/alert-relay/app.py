#!/usr/bin/env python3
"""keel-stack alert-relay: lightweight stdlib alert router & reliable notifier.

Receives Alertmanager and Grafana Unified Alerting webhooks, routes by severity
and domain route, enriches cards with 5-minute Grafana/Loki/Tempo deep links
and Runbook links, and delivers reliably (Feishu HMAC-SHA256 + strict code==0
receipt verification + exponential backoff retry + fallback failover).
Also provides bidirectional Dead-Man's-Switch (/healthz + optional outbound ping).
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import http.server
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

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


def sign_feishu(payload: dict[str, Any], sign_secret: str) -> dict[str, Any]:
    out = dict(payload)
    secret = (sign_secret or "").strip()
    if not secret:
        return out
    ts = str(int(time.time()))
    sig_key = f"{ts}\n{secret}".encode("utf-8")
    sig = base64.b64encode(hmac.new(sig_key, b"", digestmod=hashlib.sha256).digest()).decode("utf-8")
    out["timestamp"] = ts
    out["sign"] = sig
    return out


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


def build_observability_links(
    grafana_url: str,
    service: str = "",
    trace_id: str = "",
    center_ts: float | None = None,
    window_minutes: int = 5,
    runbook_url: str = "",
    has_loki: bool = True,
    has_tempo: bool = False,
) -> dict[str, str]:
    base = (grafana_url or "http://127.0.0.1:3000").strip().rstrip("/")
    now_s = time.time() if center_ts is None else float(center_ts)
    from_ms = int((now_s - window_minutes * 60) * 1000)
    to_ms = int((now_s + window_minutes * 60) * 1000)

    links: dict[str, str] = {}
    dash_params = {"from": str(from_ms), "to": str(to_ms)}
    if service:
        dash_params["var-service"] = service
    links["grafana"] = f"{base}/d/keel-saas-overview/saas-service-overview?{urllib.parse.urlencode(dash_params)}"

    if has_loki:
        if trace_id:
            expr = f'{{service_name=~".+"}} |= "{trace_id}"'
        elif service:
            expr = f'{{service_name="{service}"}}'
        else:
            expr = '{job=~".+"}'
        left = json.dumps(
            {
                "datasource": "Loki",
                "queries": [{"refId": "A", "expr": expr}],
                "range": {"from": str(from_ms), "to": str(to_ms)},
            },
            separators=(",", ":"),
        )
        links["loki"] = f"{base}/explore?{urllib.parse.urlencode({'orgId': '1', 'left': left})}"

    if has_tempo:
        if trace_id:
            q: dict[str, Any] = {"refId": "A", "queryType": "traceql", "query": trace_id}
        elif service:
            q = {"refId": "A", "queryType": "traceql", "query": f'{{resource.service.name="{service}"}}'}
        else:
            q = {"refId": "A", "queryType": "traceql", "query": "{status=error}"}
        left = json.dumps(
            {
                "datasource": "Tempo",
                "queries": [q],
                "range": {"from": str(from_ms), "to": str(to_ms)},
            },
            separators=(",", ":"),
        )
        links["tempo"] = f"{base}/explore?{urllib.parse.urlencode({'orgId': '1', 'left': left})}"

    if runbook_url:
        links["runbook"] = runbook_url.strip()

    return links


def normalize_severity(raw: str) -> str:
    val = (raw or "").strip().upper()
    if val in ("P0", "CRITICAL", "PAGE"):
        return "P0"
    if val in ("P1", "WARNING", "WARN", "HIGH"):
        return "P1"
    return "P2"


def severity_color(severity: str, status: str) -> str:
    if status.lower() == "resolved":
        return "green"
    if severity == "P0":
        return "red"
    if severity == "P1":
        return "orange"
    return "blue"


def build_payload(
    provider: str,
    title: str,
    message: str,
    severity: str,
    status: str,
    color: str,
    sign_secret: str,
    links: dict[str, str],
    meta: dict[str, Any],
    routing_key: str = "",
) -> dict[str, Any]:
    prov = provider.strip().lower()
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    link_parts: list[str] = []
    if links.get("grafana"):
        link_parts.append(f"[Grafana 5m现场]({links['grafana']})")
    if links.get("loki"):
        link_parts.append(f"[Loki 日志]({links['loki']})")
    if links.get("tempo"):
        link_parts.append(f"[Tempo 链路]({links['tempo']})")
    if links.get("runbook"):
        link_parts.append(f"[Runbook]({links['runbook']})")
    full_msg = f"{message}\n\n**快速排查**: {' | '.join(link_parts)}" if link_parts else message

    if prov == "feishu":
        elements: list[dict[str, Any]] = [{"tag": "markdown", "content": full_msg}]
        btn_labels = {"grafana": "Grafana 现场", "loki": "Loki 日志", "tempo": "Tempo 链路", "runbook": "Runbook"}
        actions = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": btn_labels[k]},
                "type": "primary" if k == "grafana" else "default",
                "url": links[k],
            }
            for k in ("grafana", "loki", "tempo", "runbook")
            if links.get(k)
        ]
        if actions:
            elements.append({"tag": "action", "actions": actions})
        return sign_feishu(
            {
                "msg_type": "interactive",
                "card": {
                    "config": {"wide_screen_mode": True},
                    "header": {
                        "title": {"tag": "plain_text", "content": title},
                        "template": color,
                    },
                    "elements": elements,
                },
            },
            sign_secret,
        )

    if prov == "slack":
        return {
            "text": f"{title}\n{full_msg}",
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
                {"type": "section", "text": {"type": "mrkdwn", "text": full_msg}},
            ],
        }

    if prov == "pagerduty":
        pd_sev = "critical" if severity == "P0" else ("warning" if severity == "P1" else "info")
        return {
            "routing_key": routing_key,
            "event_action": "resolve" if status == "resolved" else "trigger",
            "dedup_key": str(meta.get("dedup_key") or f"keel-stack-{title[:64]}"),
            "payload": {
                "summary": title[:1024],
                "source": str(meta.get("service") or "keel-stack"),
                "severity": pd_sev,
                "timestamp": now_iso,
                "custom_details": {"message": message, "links": links, **meta},
            },
        }

    return {
        "event": f"alert.{status}",
        "severity": severity,
        "title": title,
        "message": message,
        "links": links,
        "meta": meta,
        "timestamp": now_iso,
    }


def validate_receipt(provider: str, status: int, body: str) -> tuple[bool, bool, str]:
    prov = provider.strip().lower()
    if status == 429 or status >= 500:
        return False, True, f"HTTP {status}: {body[:200]}"
    if status < 200 or status >= 300:
        return False, False, f"HTTP {status}: {body[:200]}"
    if prov == "feishu":
        try:
            parsed = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            return False, True, f"Feishu non-JSON on HTTP {status}: {body[:200]}"
        if not isinstance(parsed, dict):
            return False, True, f"Feishu unexpected JSON on HTTP {status}: {body[:200]}"
        code = parsed.get("code")
        status_code = parsed.get("StatusCode")
        if code == 0 or status_code == 0:
            return True, False, f"HTTP {status} (feishu ok)"
        err_code = code if code is not None else status_code
        msg = parsed.get("msg") or parsed.get("StatusMessage") or body[:200]
        return False, True, f"Feishu error code={err_code}: {msg}"
    if prov == "slack":
        stripped = body.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict) and parsed.get("ok") is False:
                    return False, True, f"Slack error: {parsed.get('error', stripped[:200])}"
            except json.JSONDecodeError:
                pass
        return True, False, f"HTTP {status} (slack ok)"
    return True, False, f"HTTP {status}"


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
    provider = str(cfg.get("provider") or "feishu").lower()
    routes = cfg.get("routes") or DEFAULT_ROUTES
    env_var = routes.get(route_name, "")
    primary = (os.environ.get(env_var, "").strip() if env_var else "") or os.environ.get("ALERT_WEBHOOK_URL", "").strip()
    fallback = os.environ.get("ALERT_WEBHOOK_FALLBACK", "").strip()
    sign_secret = os.environ.get("FEISHU_SIGN_SECRET", "").strip()
    routing_key = os.environ.get("PAGERDUTY_ROUTING_KEY", "").strip()
    retries = max(1, int(cfg.get("retries", 3)))
    retry_delay = max(0.0, float(cfg.get("retry_delay_seconds", 2.0)))
    color = severity_color(severity, status)

    if not primary and not fallback:
        return {"delivered": False, "attempts": 0, "used_fallback": False, "detail": "no webhook configured"}

    def post_one(url: str, card_title: str, card_message: str) -> tuple[bool, int, str]:
        last_detail = ""
        for attempt in range(1, retries + 1):
            payload = build_payload(
                provider=provider,
                title=card_title,
                message=card_message,
                severity=severity,
                status=status,
                color=color,
                sign_secret=sign_secret,
                links=links,
                meta=meta,
                routing_key=routing_key,
            )
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "keel-stack-alert-relay/1"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    http_status = resp.getcode()
                    body = resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                http_status = exc.code
                body = exc.read().decode("utf-8", errors="replace")
            except Exception as exc:
                last_detail = f"network error: {exc}"
                if attempt < retries and retry_delay > 0:
                    time.sleep(retry_delay * (2 ** (attempt - 1)))
                continue

            ok, retryable, detail = validate_receipt(provider, http_status, body)
            if ok:
                return True, attempt, detail
            last_detail = detail
            if retryable and attempt < retries:
                if retry_delay > 0:
                    time.sleep(retry_delay * (2 ** (attempt - 1)))
            elif not retryable:
                return False, attempt, last_detail
        return False, retries, last_detail

    total_attempts = 0
    delivered = False
    used_fallback = False
    final_detail = ""

    if primary:
        ok, attempts, detail = post_one(primary, title, message)
        total_attempts += attempts
        if ok:
            delivered = True
            final_detail = detail
        else:
            final_detail = f"primary failed ({detail})"

    if not delivered and fallback:
        used_fallback = True
        fb_title = f"[FALLBACK] {title}" if primary else title
        fb_msg = f"{message}\n\n_Primary channel error: {final_detail}_" if primary else message
        ok, attempts, detail = post_one(fallback, fb_title, fb_msg)
        total_attempts += attempts
        if ok:
            delivered = True
            final_detail = f"delivered via fallback ({detail})"
        else:
            final_detail = f"{final_detail}; fallback failed ({detail})" if primary else f"fallback failed ({detail})"

    with METRICS_LOCK:
        key = (route_name, severity, "delivered" if delivered else "failed")
        DELIVERY_COUNTS[key] = DELIVERY_COUNTS.get(key, 0) + 1

    return {
        "delivered": delivered,
        "attempts": total_attempts,
        "used_fallback": used_fallback,
        "detail": final_detail,
        "route": route_name,
        "severity": severity,
    }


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
        links = build_observability_links(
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
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[alert-relay] {self.address_string()} - {fmt % args}\n")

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

            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path not in ("/webhook/alertmanager", "/webhook/grafana"):
                self._send_json(404, {"error": "not found"})
                return
            source = "alertmanager" if path.endswith("alertmanager") else "grafana"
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

            results = process_webhook(cfg, source, payload if isinstance(payload, dict) else {})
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
