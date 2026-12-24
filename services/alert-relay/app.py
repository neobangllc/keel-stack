#!/usr/bin/env python3
"""keel-stack alert-relay: lightweight stdlib alert router & reliable notifier.

Receives Alertmanager and Grafana Unified Alerting webhooks, routes by severity
and domain route, enriches cards with 5-minute Grafana/Loki/Tempo deep links
and Runbook links, and delivers reliably (Feishu HMAC-SHA256 + strict code==0
receipt verification + exponential backoff retry + fallback failover).
Also provides bidirectional Dead-Man's-Switch (/healthz + optional outbound ping).

Notification hub endpoints (docs/notification-hub.md):
  POST /ingest/<name>        provider webhook -> mapping -> Alertmanager /api/v2/alerts
  POST /ingest/email         email (JSON: from, subject, text, auth) -> mapping -> Alertmanager
  GET|POST /heartbeat/<name> scheduled job check-in (exported as keel_heartbeat_last_seen_timestamp_seconds)
  POST /webhook/watchdog     always-firing Watchdog alert -> outbound dead-man's-switch ping
  POST /digest/flush         send the P2 digest now; GET /digest shows what is buffered
  POST /-/reload             re-read the config file (keel-stack build --reload)
  GET|PUT /demo/metrics/<n>  demo metric source (only with "demo": true)
  IMAP polling (ingest.imap) feeds the same path as /ingest/email
Routes may fan out to several channels (feishu, slack, telegram, discord, webhook).
"""
from __future__ import annotations

import collections
import datetime
import hashlib
import hmac
import base64
import http.server
import imaplib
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
try:
    import keel_ingest as ingest  # container / rendered build context
except ImportError:  # running from a repo checkout (tests, local dev)
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
    from keel_stack import ingest

START_TIME = time.time()
METRICS_LOCK = threading.Lock()
DELIVERY_COUNTS: dict[tuple[str, str, str], int] = {}
DEADMAN_COUNTS: dict[str, int] = {"ok": 0, "failed": 0}
CHANNEL_COUNTS: dict[tuple[str, str, str], int] = {}
INGEST_COUNTS: dict[tuple[str, str], int] = {}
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
        # Hub settings (rendered by `keel-stack build`; absent in `keel-stack sync` configs).
        "severity_routes": {"P0": "p0_prod", "P1": "p1_ops", "P2": "p1_ops"},
        "observability_links": True,
        "state_file": "",
        "digest": {"mode": "off"},
        "ingest": {"alertmanager_url": "", "mappings": [], "lookups": {}},
        "heartbeats": {},
    }
    CONFIG_STATE["sha256"] = ""
    if cfg_path and os.path.isfile(cfg_path):
        with open(cfg_path, "rb") as fh:
            raw = fh.read()
        loaded = json.loads(raw.decode("utf-8"))
        if isinstance(loaded, dict):
            base.update(loaded)
        # `keel-stack doctor` compares this with the sha256 of the generated relay/config.json
        CONFIG_STATE["sha256"] = hashlib.sha256(raw).hexdigest()
    CONFIG_STATE["loaded_at"] = time.time()
    return base


CONFIG_STATE: dict[str, Any] = {"sha256": "", "loaded_at": 0.0}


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


def route_channels(cfg: dict[str, Any], route_name: str) -> list[dict[str, Any]]:
    """Channel entries of a route. A plain string is the legacy form: one env var, cfg provider."""
    routes = cfg.get("routes") or DEFAULT_ROUTES
    spec = routes.get(route_name, "")
    if isinstance(spec, list):
        return [c for c in spec if isinstance(c, dict)]
    return [
        {
            "channel": str(cfg.get("provider") or "feishu"),
            "webhook_env": str(spec or ""),
            "url_env": str(spec or ""),
            "fallback_env": "ALERT_WEBHOOK_FALLBACK",
            "sign_secret_env": "FEISHU_SIGN_SECRET",
            "routing_key_env": "PAGERDUTY_ROUTING_KEY",
            "legacy": True,
        }
    ]


def _env(name: Any) -> str:
    return os.environ.get(str(name), "").strip() if name else ""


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
    """Send one card to every channel of the route. Delivered when at least one channel accepted it."""
    channels = route_channels(cfg, route_name)
    per_channel: list[dict[str, Any]] = []
    for ch in channels:
        kind = str(ch.get("channel") or "feishu").lower()
        target = notify.get_channel(kind).target(ch, dict(os.environ))
        if not target.url and ch.get("legacy"):
            target.url = _env("ALERT_WEBHOOK_URL")
        res = notify.send_reliable(
            provider=kind,
            primary_url=target.url,
            fallback_url=_env(ch.get("fallback_env")),
            sign_secret=target.sign_secret,
            title=title,
            message=message,
            severity=severity,
            event=f"alert.{status}",
            color=notify.severity_color(severity, status),
            links=links,
            meta={**meta, "status": status},
            retries=int(cfg.get("retries", 3)),
            retry_delay=float(cfg.get("retry_delay_seconds", 2.0)),
            routing_key=target.routing_key,
            user_agent="keel-stack-alert-relay/1",
            mentions=[str(m) for m in ch.get("mention") or []] if status == "firing" else None,
            chat_id=target.chat_id,
        )
        res["channel"] = kind
        if res["attempts"]:
            with METRICS_LOCK:
                ckey = (route_name, kind, "delivered" if res["delivered"] else "failed")
                CHANNEL_COUNTS[ckey] = CHANNEL_COUNTS.get(ckey, 0) + 1
        if not res["delivered"]:
            sys.stderr.write(f"[alert-relay] delivery failed route={route_name} channel={kind}: {res['detail']}\n")
        per_channel.append(res)
    delivered = any(r["delivered"] for r in per_channel)
    attempts = sum(r["attempts"] for r in per_channel)
    out: dict[str, Any] = {
        "delivered": delivered,
        "attempts": attempts,
        "used_fallback": any(r.get("used_fallback") for r in per_channel),
        "detail": "; ".join(f"{r['channel']}: {r['detail']}" for r in per_channel) or "route has no channels",
        "channels": per_channel,
    }
    if attempts:
        with METRICS_LOCK:
            key = (route_name, severity, "delivered" if delivered else "failed")
            DELIVERY_COUNTS[key] = DELIVERY_COUNTS.get(key, 0) + 1
    out.update({"route": route_name, "severity": severity})
    return out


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
        service = str(
            labels.get("project") or labels.get("resource") or labels.get("service") or labels.get("job") or labels.get("container") or ""
        )
        explicit_route = str(labels.get("route") or "").strip()
        if explicit_route:
            route = explicit_route
        elif service and service in (cfg.get("service_routes") or {}):
            route = str(cfg["service_routes"][service])
        else:
            route = str((cfg.get("severity_routes") or {}).get(sev) or ("p0_prod" if sev == "P0" else "p1_ops"))
        if digest_buffers(cfg, route, sev):
            DIGEST.add(a, status, sev, route)
            continue
        grouped.setdefault((route, sev, status, service), []).append(a)
    if DIGEST.dirty:
        DIGEST.save()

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
        if cfg.get("observability_links", True):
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
        else:
            links = {"runbook": runbook} if runbook else {}
        if first_ann.get("url"):
            links["url"] = str(first_ann["url"])

        tag = "RESOLVED" if status == "resolved" else sev
        count_suffix = f" (+{len(group_alerts) - 1} more)" if len(group_alerts) > 1 else ""
        svc_part = f" [{service}]" if service else ""
        title = f"[{tag}]{svc_part} {alertname}{count_suffix}"

        lines = [
            f"**Source**: `{source}` | **Route**: `{route}` | **Status**: `{status.upper()}`",
        ]
        if first_labels.get("project") or first_labels.get("resource"):
            parts = [f"**{k.capitalize()}**: `{first_labels[k]}`" for k in ("project", "resource", "provider") if first_labels.get(k)]
            lines.append(" | ".join(parts))
        elif service:
            lines.append(f"**Service**: `{service}`")
        if first_ann.get("used_by") and first_ann.get("used_by") != "-":
            lines.append(f"**影响项目**: {first_ann['used_by']}")
        for idx, item in enumerate(group_alerts[:5], start=1):
            ann = item.get("annotations") or {}
            lbl = item.get("labels") or {}
            summary = ann.get("summary") or ann.get("title") or lbl.get("alertname") or "Alert"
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


_SENTRY_DEPRECATION_LOGGED = False


def process_sentry_webhook(cfg: dict[str, Any], payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Sentry (legacy WebHooks plugin) issue alert -> notify card via the shared notifier.

    Deprecated in v0.5.0: new configs send Sentry to /ingest/sentry, which goes through
    Alertmanager (grouping, silences, P0/P1/P2 routing). Kept until the next minor version.
    """
    global _SENTRY_DEPRECATION_LOGGED
    if not _SENTRY_DEPRECATION_LOGGED:
        sys.stderr.write(
            "[alert-relay] DEPRECATED: /webhook/sentry sends straight to the channel and will be removed after v0.5.x; "
            "point Sentry at /ingest/sentry (via Alertmanager) instead. See docs/notification-hub.md\n"
        )
        _SENTRY_DEPRECATION_LOGGED = True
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


# ---------------------------------------------------------------------------
# Hub state: P2 digest buffer, heartbeat check-ins, watchdog. Kept in memory and
# written to cfg["state_file"] (atomic replace) so a restart loses nothing.
# ---------------------------------------------------------------------------
class HubState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.path = ""
        self.firing: dict[str, dict[str, Any]] = {}
        self.resolved: list[dict[str, Any]] = []
        self.heartbeats: dict[str, float] = {}
        self.watchdog_last = 0.0
        self.last_digest = 0.0
        self.last_digest_day = ""
        self.dirty = False

    def load(self, path: str) -> None:
        self.path = path
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"[alert-relay] cannot read state file {path}: {exc}; starting empty\n")
            return
        with self.lock:
            self.firing = dict(data.get("digest_firing") or {})
            self.resolved = list(data.get("digest_resolved") or [])
            self.heartbeats = {str(k): float(v) for k, v in (data.get("heartbeats") or {}).items()}
            self.last_digest = float(data.get("last_digest") or 0)
            self.last_digest_day = str(data.get("last_digest_day") or "")

    def save(self) -> None:
        with self.lock:
            self.dirty = False
            if not self.path:
                return
            data = {
                "digest_firing": self.firing,
                "digest_resolved": self.resolved[-500:],
                "heartbeats": self.heartbeats,
                "last_digest": self.last_digest,
                "last_digest_day": self.last_digest_day,
            }
        tmp = f"{self.path}.tmp"
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, self.path)
        except OSError as exc:
            sys.stderr.write(f"[alert-relay] cannot write state file {self.path}: {exc}\n")

    @staticmethod
    def fingerprint(alert: dict[str, Any]) -> str:
        fp = str(alert.get("fingerprint") or "")
        if fp:
            return fp
        labels = alert.get("labels") or {}
        return json.dumps(sorted((str(k), str(v)) for k, v in labels.items()), separators=(",", ":"))

    def add(self, alert: dict[str, Any], status: str, severity: str, route: str) -> None:
        key = self.fingerprint(alert)
        now = time.time()
        labels = dict(alert.get("labels") or {})
        ann = dict(alert.get("annotations") or {})
        with self.lock:
            if status == "resolved":
                prev = self.firing.pop(key, None)
                if prev is not None:
                    self.resolved.append({"labels": labels, "annotations": ann, "resolved_at": now, "route": route})
            else:
                prev = self.firing.get(key) or {}
                self.firing[key] = {
                    "labels": labels,
                    "annotations": ann,
                    "severity": severity,
                    "route": route,
                    "first_seen": prev.get("first_seen") or parse_iso_timestamp(str(alert.get("startsAt") or "")),
                    "last_seen": now,
                }
            self.dirty = True

    def prune(self, max_age: float) -> None:
        cutoff = time.time() - max_age
        with self.lock:
            stale = [k for k, v in self.firing.items() if float(v.get("last_seen") or 0) < cutoff]
            for k in stale:
                self.firing.pop(k, None)
            if stale:
                self.dirty = True


DIGEST = HubState()


def digest_buffers(cfg: dict[str, Any], route: str, severity: str) -> bool:
    d = cfg.get("digest") or {}
    if str(d.get("mode") or "off") != "relay":
        return False
    return severity in (d.get("severities") or ["P2"])


def _alert_line(item: dict[str, Any]) -> str:
    lbl = item.get("labels") or {}
    ann = item.get("annotations") or {}
    summary = ann.get("summary") or ann.get("title") or lbl.get("alertname") or "Alert"
    where = " / ".join(str(lbl[k]) for k in ("project", "resource") if lbl.get(k))
    url = ann.get("url")
    text = f"**{summary}**" + (f" (`{where}`)" if where else "")
    return text + (f" [打开]({url})" if url else "")


def send_digest(cfg: dict[str, Any], reason: str = "scheduled") -> dict[str, Any]:
    """One card listing every buffered P2 alert still firing, plus what resolved since the last digest."""
    d = cfg.get("digest") or {}
    DIGEST.prune(ingest.parse_duration(d.get("stale_after"), 3 * 86400.0))
    with DIGEST.lock:
        firing = sorted(DIGEST.firing.values(), key=lambda v: float(v.get("first_seen") or 0))
        resolved = list(DIGEST.resolved)
    if not firing and not resolved and not d.get("send_empty", False):
        with DIGEST.lock:
            DIGEST.last_digest = time.time()
        DIGEST.save()
        return {"delivered": True, "sent": False, "detail": "nothing to report", "firing": 0, "resolved": 0}
    limit = int(d.get("max_items", 30))
    lines = [f"**待处理（本周内）**: {len(firing)} 条 | **自上次汇总已恢复**: {len(resolved)} 条"]
    for idx, item in enumerate(firing[:limit], start=1):
        since = datetime.datetime.fromtimestamp(float(item.get("first_seen") or time.time()), datetime.timezone.utc).strftime("%m-%d %H:%M UTC")
        lines.append(f"{idx}. {_alert_line(item)} — 自 {since}")
    if len(firing) > limit:
        lines.append(f"... 另有 {len(firing) - limit} 条，见 Alertmanager。")
    if resolved:
        names = sorted({str((r.get("labels") or {}).get("alertname") or "Alert") for r in resolved})
        lines.append("已恢复: " + ", ".join(names[:10]) + (" ..." if len(names) > 10 else ""))
    route = str(d.get("route") or (cfg.get("severity_routes") or {}).get("P2") or "p1_ops")
    title = f"[P2 汇总] {cfg.get('stack_name', 'keel-stack')}: {len(firing)} 条待处理"
    res = deliver_reliable(
        cfg=cfg,
        route_name=route,
        title=title,
        message="\n".join(lines),
        severity="P2",
        status="firing",
        links={},
        meta={"source": "digest", "reason": reason, "alertname": "P2Digest"},
    )
    if res.get("delivered"):
        with DIGEST.lock:
            DIGEST.resolved = []
            DIGEST.last_digest = time.time()
        DIGEST.save()
    res.update({"sent": True, "firing": len(firing), "resolved": len(resolved)})
    return res


def _digest_now(cfg: dict[str, Any]) -> datetime.datetime:
    tz_name = str((cfg.get("digest") or {}).get("timezone") or "UTC")
    try:
        from zoneinfo import ZoneInfo

        return datetime.datetime.now(ZoneInfo(tz_name))
    except Exception:
        return datetime.datetime.now(datetime.timezone.utc)


def digest_due(cfg: dict[str, Any], now: datetime.datetime | None = None) -> bool:
    """True once per day, at or after digest.at (HH:MM) in digest.timezone."""
    d = cfg.get("digest") or {}
    now = now or _digest_now(cfg)
    hh, _, mm = str(d.get("at") or "09:00").partition(":")
    at = now.replace(hour=int(hh), minute=int(mm or 0), second=0, microsecond=0)
    return now >= at and DIGEST.last_digest_day != now.strftime("%Y-%m-%d")


def start_digest_thread(cfg: dict[str, Any], stop_event: threading.Event) -> None:
    if str((cfg.get("digest") or {}).get("mode") or "off") != "relay":
        return

    def loop() -> None:
        while not stop_event.is_set():
            try:
                now = _digest_now(cfg)
                if digest_due(cfg, now):
                    res = send_digest(cfg)
                    if res.get("delivered"):
                        with DIGEST.lock:
                            DIGEST.last_digest_day = now.strftime("%Y-%m-%d")
                        DIGEST.save()
            except Exception as exc:  # never let the scheduler die
                sys.stderr.write(f"[alert-relay] digest error: {exc}\n")
            stop_event.wait(30)

    threading.Thread(target=loop, name="p2-digest", daemon=True).start()


def record_heartbeat(cfg: dict[str, Any], name: str) -> bool:
    if name not in (cfg.get("heartbeats") or {}):
        return False
    with DIGEST.lock:
        DIGEST.heartbeats[name] = time.time()
    DIGEST.save()
    return True


_LAST_WATCHDOG_PING = [0.0]


def record_watchdog(cfg: dict[str, Any]) -> dict[str, Any]:
    """Alertmanager's always-firing Watchdog reached us: the pipeline works. Ping outward (at most once a minute)."""
    now = time.time()
    with DIGEST.lock:
        DIGEST.watchdog_last = now
    url = os.environ.get("DEADMAN_HEARTBEAT_URL", "").strip() or str((cfg.get("deadman") or {}).get("heartbeat_url") or "").strip()
    if not url or now - _LAST_WATCHDOG_PING[0] < 60:
        return {"ok": True, "pinged": False}
    _LAST_WATCHDOG_PING[0] = now
    try:
        req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json", "User-Agent": "keel-stack-watchdog/1"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            _ = resp.read()
        with METRICS_LOCK:
            DEADMAN_COUNTS["ok"] += 1
        return {"ok": True, "pinged": True}
    except Exception as exc:
        with METRICS_LOCK:
            DEADMAN_COUNTS["failed"] += 1
        return {"ok": True, "pinged": False, "detail": f"deadman ping failed: {exc}"}


def alertmanager_auth_headers() -> dict[str, str]:
    """Basic auth for a hosted Alertmanager (Grafana Cloud); none for the bundled one."""
    user, password = os.environ.get("ALERTMANAGER_USERNAME", ""), os.environ.get("ALERTMANAGER_PASSWORD", "")
    if not user and not password:
        return {}
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")}


# IMAP email source: polls a mailbox and feeds the same ingest path as POST /ingest/email.
IMAP_FACTORY: Any = imaplib.IMAP4_SSL


def poll_imap_once(cfg: dict[str, Any]) -> list[tuple[int, dict[str, Any]]]:
    icfg = (cfg.get("ingest") or {}).get("imap") or {}
    host = _env(icfg.get("host_env") or "IMAP_HOST")
    user = _env(icfg.get("user_env") or "IMAP_USER")
    password = _env(icfg.get("password_env") or "IMAP_PASSWORD")
    if not (host and user and password):
        return []
    results: list[tuple[int, dict[str, Any]]] = []
    conn = IMAP_FACTORY(host, int(icfg.get("port") or 993))
    try:
        conn.login(user, password)
        conn.select(str(icfg.get("folder") or "INBOX"))
        typ, data = conn.search(None, "UNSEEN")
        for num in (data[0].split() if typ == "OK" and data and data[0] else []):
            typ, msg_data = conn.fetch(num, "(RFC822)")  # fetching marks the message \Seen
            raw = next((part[1] for part in msg_data or [] if isinstance(part, tuple)), b"")
            if not raw:
                continue
            doc = ingest.parse_raw_email(raw)
            results.append(process_ingest(cfg, "email", "email", raw, doc, {}))
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return results


def start_imap_thread(cfg: dict[str, Any], stop_event: threading.Event) -> None:
    icfg = (cfg.get("ingest") or {}).get("imap") or {}
    if not icfg.get("enabled"):
        return
    interval = max(30, int(icfg.get("interval_seconds") or 60))

    def loop() -> None:
        while not stop_event.is_set():
            try:
                poll_imap_once(cfg)
            except Exception as exc:
                sys.stderr.write(f"[alert-relay] IMAP poll failed: {exc}\n")
            stop_event.wait(interval)

    threading.Thread(target=loop, name="imap-poll", daemon=True).start()


# Demo metric sources (hub.demo / resources.*.demo): Prometheus scrapes GET /demo/metrics/<name>;
# PUT the exposition text you want it to see. Only enabled when cfg["demo"] is true.
DEMO_METRICS: dict[str, str] = {}


def _count_ingest(mapping: str, result: str) -> None:
    with METRICS_LOCK:
        INGEST_COUNTS[(mapping, result)] = INGEST_COUNTS.get((mapping, result), 0) + 1


def process_ingest(cfg: dict[str, Any], kind: str, name: str, raw: bytes, payload: dict[str, Any], headers: dict[str, str]) -> tuple[int, dict[str, Any]]:
    """Provider event -> mapping -> Alertmanager. Returns (http status, body)."""
    icfg = cfg.get("ingest") or {}
    mappings = [m for m in icfg.get("mappings") or [] if isinstance(m, dict)]
    mapping = ingest.match_mapping(mappings, kind, name, payload, headers)
    label = f"{kind}:{name}" if kind == "webhook" else "email"
    if mapping is None:
        _count_ingest(label, "ignored")
        return 202, {"ok": True, "accepted": False, "detail": "no mapping matched; ignored"}
    mlabel = f"{mapping.get('provider')}.{kind}"
    ok, detail = ingest.verify_request(mapping, raw, headers, dict(os.environ))
    if not ok:
        _count_ingest(mlabel, "rejected")
        return 401, {"ok": False, "error": detail}
    try:
        alert = ingest.build_alert(mapping, payload, icfg.get("lookups") or {})
    except Exception as exc:
        _count_ingest(mlabel, "error")
        return 400, {"ok": False, "error": f"mapping failed: {exc}"}
    am = str(icfg.get("alertmanager_url") or os.environ.get("ALERTMANAGER_URL", "")).rstrip("/")
    if not am:
        _count_ingest(mlabel, "error")
        return 503, {"ok": False, "error": "ingest.alertmanager_url is not configured"}
    req = urllib.request.Request(
        f"{am}/api/v2/alerts",
        data=json.dumps([alert]).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "keel-stack-ingest/1", **alertmanager_auth_headers()},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            _ = resp.read()
    except Exception as exc:
        _count_ingest(mlabel, "error")
        sys.stderr.write(f"[alert-relay] ingest {mlabel}: Alertmanager unreachable: {exc}\n")
        return 502, {"ok": False, "error": f"Alertmanager unreachable: {exc}"}
    _count_ingest(mlabel, "accepted")
    return 200, {"ok": True, "accepted": True, "mapping": mlabel, "alert": alert}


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
                        "config_sha256": CONFIG_STATE.get("sha256", ""),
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
                    for (route, ch, st), cnt in sorted(CHANNEL_COUNTS.items()):
                        lines.append(f'keel_alert_relay_channel_deliveries_total{{route="{route}",channel="{ch}",status="{st}"}} {cnt}')
                    for (mp, res), cnt in sorted(INGEST_COUNTS.items()):
                        lines.append(f'keel_hub_ingest_total{{mapping="{mp}",result="{res}"}} {cnt}')
                with DIGEST.lock:
                    hb = dict(DIGEST.heartbeats)
                    wd = DIGEST.watchdog_last
                    buffered = len(DIGEST.firing)
                hb_cfg = cfg.get("heartbeats") or {}
                if hb_cfg:
                    lines.append("# HELP keel_heartbeat_last_seen_timestamp_seconds Unix time of the last check-in of a declared heartbeat.")
                    lines.append("# TYPE keel_heartbeat_last_seen_timestamp_seconds gauge")
                    for name in sorted(hb_cfg):
                        if name in hb:
                            project = str((hb_cfg.get(name) or {}).get("project") or "")
                            lines.append(f'keel_heartbeat_last_seen_timestamp_seconds{{heartbeat="{name}",project="{project}"}} {hb[name]:.3f}')
                if wd:
                    lines.append(f"keel_hub_watchdog_last_seen_timestamp_seconds {wd:.3f}")
                if str((cfg.get("digest") or {}).get("mode") or "off") == "relay":
                    lines.append(f"keel_hub_digest_buffered_alerts {buffered}")
                body = ("\n".join(lines) + "\n").encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/heartbeat/"):
                self._heartbeat(path)
                return

            if path.startswith("/demo/metrics/") and cfg.get("demo"):
                text = DEMO_METRICS.get(path[len("/demo/metrics/"):].strip("/"), "")
                raw_out = text.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4")
                self.send_header("Content-Length", str(len(raw_out)))
                self.end_headers()
                self.wfile.write(raw_out)
                return

            if path == "/digest":
                if not authorized(self):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                with DIGEST.lock:
                    items = [{"labels": v.get("labels"), "first_seen": v.get("first_seen")} for v in DIGEST.firing.values()]
                    body_d = {"mode": (cfg.get("digest") or {}).get("mode", "off"), "firing": items, "resolved_since_last": len(DIGEST.resolved), "last_digest": DIGEST.last_digest}
                self._send_json(200, body_d)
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

        def _heartbeat(self, path: str) -> None:
            if not authorized(self):
                self._send_json(401, {"error": "unauthorized"})
                return
            name = path[len("/heartbeat/"):].strip("/")
            if record_heartbeat(cfg, name):
                self._send_json(200, {"ok": True, "heartbeat": name})
            else:
                self._send_json(404, {"error": f"unknown heartbeat {name!r}; declare it in stack.yml projects.*.heartbeats"})

        def do_PUT(self) -> None:
            self.do_POST()

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path.startswith("/heartbeat/"):
                self._heartbeat(path)
                return
            hub_paths = path.startswith("/ingest/") or path in ("/webhook/watchdog", "/digest/flush", "/-/reload") or (path.startswith("/demo/metrics/") and cfg.get("demo"))
            if path not in ("/webhook/alertmanager", "/webhook/grafana", "/webhook/sentry") and not hub_paths:
                self._send_json(404, {"error": "not found"})
                return
            if not authorized(self):
                self._send_json(401, {"error": "unauthorized"})
                return
            if path == "/-/reload":
                # Re-read ALERT_RELAY_CONFIG in place (keel-stack build --reload); state is kept.
                try:
                    fresh = load_config()
                except (OSError, ValueError) as exc:
                    self._send_json(500, {"ok": False, "error": f"config not reloaded: {exc}"})
                    return
                cfg.clear()
                cfg.update(fresh)
                self._send_json(200, {"ok": True, "config_sha256": CONFIG_STATE.get("sha256", "")})
                return
            if path == "/digest/flush":
                self._send_json(200, send_digest(cfg, reason="manual"))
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
            ctype = str(self.headers.get("Content-Type", "")).split(";")[0].strip().lower()
            if path.startswith("/demo/metrics/"):
                DEMO_METRICS[path[len("/demo/metrics/"):].strip("/")] = raw.decode("utf-8", errors="replace")
                self._send_json(200, {"ok": True})
                return
            if path == "/ingest/email" and ctype in ("message/rfc822", "text/plain"):
                doc = ingest.parse_raw_email(raw)
                code, out = process_ingest(cfg, "email", "email", raw, doc, {k: v for k, v in self.headers.items()})
                self._send_json(code, out)
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": f"invalid JSON: {exc}"})
                return

            body = payload if isinstance(payload, dict) else {}
            if path.startswith("/ingest/"):
                name = path[len("/ingest/"):].strip("/")
                kind = "email" if name == "email" else "webhook"
                if kind == "email":
                    body = ingest.normalize_email_body(body)
                code, out = process_ingest(cfg, kind, name, raw, body, {k: v for k, v in self.headers.items()})
                self._send_json(code, out)
                return
            if path == "/webhook/watchdog":
                self._send_json(200, record_watchdog(cfg))
                return
            results = process_sentry_webhook(cfg, body) if source == "sentry" else process_webhook(cfg, source, body)
            all_ok = all(r.get("delivered") for r in results) if results else True
            self._send_json(200 if all_ok else 502, {"ok": all_ok, "results": results})

    return Handler


def main() -> int:
    cfg = load_config()
    host = os.environ.get("ALERT_RELAY_HOST", "0.0.0.0")
    port = int(os.environ.get("ALERT_RELAY_PORT", "9095"))
    stop_event = threading.Event()
    DIGEST.load(str(cfg.get("state_file") or os.environ.get("ALERT_RELAY_STATE_FILE", "")))
    start_deadman_thread(cfg, stop_event)
    start_digest_thread(cfg, stop_event)
    start_imap_thread(cfg, stop_event)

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
