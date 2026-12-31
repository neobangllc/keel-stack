#!/usr/bin/env python3
"""keel-stack alert-relay: the notification hub's edge (standard library only).

Endpoints (docs/notification-hub.md §7.4). Two tokens, both required to start:
ALERT_RELAY_INGEST_TOKEN for senders, ALERT_RELAY_ADMIN_TOKEN for operators and Prometheus.

  ingest token (Authorization: Bearer):
    POST /webhook/alertmanager, /webhook/grafana   alert groups -> cards to the webhooks of their level (notify)
    POST /webhook/watchdog                         always-firing Watchdog -> ping the dead-man's switch
    GET|POST /heartbeat/<name>                     scheduled job check-in
    POST /ingest/<name>, /ingest/email             provider event -> mapping -> Alertmanager /api/v2/alerts
                                                   (a mapping with `verify` is authenticated by its signature)
  admin token (Authorization: Bearer):
    GET /metrics, GET /digest, POST /digest/flush, POST /-/reload, GET|PUT /demo/metrics/<n> (demo only)
  public:
    GET /healthz, /readyz

IMAP polling (ingest.imap) feeds the same path as /ingest/email.
Delivery lives in keel_stack/notify.py (bundled as keel_notify.py), event mapping in
keel_stack/ingest.py (bundled as keel_ingest.py).
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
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

try:
    import keel_notify as notify  # container image
except ImportError:  # running from a repo checkout (tests, local dev)
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
    from keel_stack import notify
try:
    import keel_ingest as ingest  # container image
except ImportError:  # running from a repo checkout (tests, local dev)
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
    from keel_stack import ingest

START_TIME = time.time()
METRICS_LOCK = threading.Lock()
DELIVERY_COUNTS: dict[tuple[str, str], int] = {}
DEADMAN_COUNTS: dict[str, int] = {"ok": 0, "failed": 0}
CHANNEL_COUNTS: dict[tuple[str, str, str], int] = {}
INGEST_COUNTS: dict[tuple[str, str], int] = {}
# Alertmanager/Grafana batches are a few KB; cap bodies so a bad client can't exhaust memory.
MAX_BODY_BYTES = int(os.environ.get("ALERT_RELAY_MAX_BODY_BYTES", str(1024 * 1024)))
# Alerts listed in one card (the title says how many more there are).
CARD_MAX_ALERTS = 5

INGEST_TOKEN_ENV = "ALERT_RELAY_INGEST_TOKEN"
ADMIN_TOKEN_ENV = "ALERT_RELAY_ADMIN_TOKEN"
LEGACY_TOKEN_ENV = "ALERT_RELAY_WEBHOOK_TOKEN"   # removed in v0.10.0


def U(value: Any) -> str:
    """External text (labels, annotations): every channel escapes it when rendering."""
    return notify.untrusted(value)


# ---------------------------------------------------------------------------
# Configuration: read from ALERT_RELAY_CONFIG (relay/config.json of `keel-stack build`).
# Requests and background threads read CONFIG.get() once and use that snapshot; /-/reload
# builds a complete new dict and swaps the reference, so nobody ever sees a half-loaded config.
# ---------------------------------------------------------------------------
CONFIG_STATE: dict[str, Any] = {"sha256": "", "loaded_at": 0.0}


def load_config() -> dict[str, Any]:
    cfg_path = os.environ.get("ALERT_RELAY_CONFIG", "/etc/alert-relay/config.json")
    base: dict[str, Any] = {
        "stack_name": "keel-stack",
        "retries": 3,
        "retry_delay_seconds": 2.0,
        "timezone": "UTC",
        "notify": {},   # level -> channel entries (stack.yml notify)
        "state_file": "",
        "digest": {"mode": "off"},
        "ingest": {"alertmanager_url": "", "mappings": [], "lookups": {}},
        "heartbeats": {},
        "deadman": {"heartbeat_url": ""},
    }
    sha = ""
    if cfg_path and os.path.isfile(cfg_path):
        with open(cfg_path, "rb") as fh:
            raw = fh.read()
        loaded = json.loads(raw.decode("utf-8"))
        if isinstance(loaded, dict):
            base.update(loaded)
        sha = hashlib.sha256(raw).hexdigest()
    CONFIG_STATE.update(sha256=sha, loaded_at=time.time())
    return base


class ConfigHolder:
    """The current config. get() returns a dict that is never mutated afterwards."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg

    def get(self) -> dict[str, Any]:
        return self._cfg

    def set(self, cfg: dict[str, Any]) -> None:
        self._cfg = cfg   # one reference assignment: atomic for every reader


def _holder(cfg: dict[str, Any] | ConfigHolder) -> ConfigHolder:
    return cfg if isinstance(cfg, ConfigHolder) else ConfigHolder(cfg)


def token_problems(env: dict[str, str] | None = None) -> list[str]:
    """Why the relay must not start with this environment (empty list: fine)."""
    env = dict(os.environ) if env is None else env
    ingest_t, admin_t = env.get(INGEST_TOKEN_ENV, "").strip(), env.get(ADMIN_TOKEN_ENV, "").strip()
    out = []
    if env.get(LEGACY_TOKEN_ENV, "").strip() and not (ingest_t or admin_t):
        out.append(f"{LEGACY_TOKEN_ENV} was replaced in v0.10.0 by {INGEST_TOKEN_ENV} (senders) and {ADMIN_TOKEN_ENV} "
                   "(operators, Prometheus); set both (CHANGELOG.md 0.10.0)")
    else:
        for name, val in ((INGEST_TOKEN_ENV, ingest_t), (ADMIN_TOKEN_ENV, admin_t)):
            if not val:
                out.append(f"{name} is not set (generate one with: openssl rand -hex 32)")
    if ingest_t and admin_t and hmac.compare_digest(ingest_t, admin_t):
        out.append(f"{INGEST_TOKEN_ENV} and {ADMIN_TOKEN_ENV} must be different")
    return out


def unsigned_mappings(cfg: dict[str, Any], env: dict[str, str] | None = None) -> list[str]:
    """Mappings that declare `verify` while their secret is empty: their events are rejected."""
    env = dict(os.environ) if env is None else env
    out = []
    for m in (cfg.get("ingest") or {}).get("mappings") or []:
        if isinstance(m, dict):
            absent = ingest.missing_secret(m, env)
            if absent:
                out.append(f"{m.get('provider')}.{m.get('kind')} (/ingest/{m.get('name') or 'email'}): {absent} is empty")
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


def _zone(name: str) -> datetime.tzinfo:
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(name)
    except Exception:
        return datetime.timezone.utc


def hub_timezone(cfg: dict[str, Any]) -> str:
    return str(cfg.get("timezone") or (cfg.get("digest") or {}).get("timezone") or "UTC")


def format_time(cfg: dict[str, Any], ts: float) -> str:
    """A time shown on a card, in hub.timezone."""
    tz = hub_timezone(cfg)
    return datetime.datetime.fromtimestamp(float(ts), _zone(tz)).strftime("%m-%d %H:%M") + f" ({tz})"


def normalize_severity(raw: str) -> str:
    val = (raw or "").strip().upper()
    if val in ("P0", "CRITICAL", "PAGE"):
        return "P0"
    if val in ("P1", "WARNING", "WARN", "HIGH"):
        return "P1"
    return "P2"


def level_channels(cfg: dict[str, Any], severity: str) -> list[dict[str, Any]]:
    """Channel entries of a level (stack.yml notify.<level>)."""
    spec = (cfg.get("notify") or {}).get(severity)
    return [c for c in spec if isinstance(c, dict)] if isinstance(spec, list) else []


def resolve_channel(entry: dict[str, Any], env: dict[str, str]) -> str:
    """Channel name of an entry; "auto" entries are detected from their webhook URL."""
    kind = str(entry.get("channel") or AUTO_CHANNEL).lower()
    if kind != AUTO_CHANNEL:
        return kind
    return notify.detect_channel(env.get(str(entry.get("webhook_env") or ""), "")).name


AUTO_CHANNEL = "auto"


def deliver_reliable(
    cfg: dict[str, Any],
    title: str,
    message: str,
    severity: str,
    status: str,
    links: dict[str, str],
    meta: dict[str, Any],
    mention: bool = True,
) -> dict[str, Any]:
    """Send one card to every webhook of the level. Delivered when at least one channel accepted it."""
    per_channel: list[dict[str, Any]] = []
    env = dict(os.environ)
    for ch in level_channels(cfg, severity):
        kind = resolve_channel(ch, env)
        target = notify.get_channel(kind).target(ch, env)
        res = notify.send_reliable(
            provider=kind,
            primary_url=target.url,
            fallback_url=os.environ.get(str(ch.get("fallback_env") or ""), "").strip() if ch.get("fallback_env") else "",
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
            mentions=[str(m) for m in ch.get("mention") or []] if (mention and status == "firing") else None,
            chat_id=target.chat_id,
        )
        res["channel"] = kind
        if res["attempts"]:
            with METRICS_LOCK:
                ckey = (severity, kind, "delivered" if res["delivered"] else "failed")
                CHANNEL_COUNTS[ckey] = CHANNEL_COUNTS.get(ckey, 0) + 1
        if not res["delivered"]:
            sys.stderr.write(f"[alert-relay] delivery failed level={severity} channel={kind}: {res['detail']}\n")
        per_channel.append(res)
    delivered = any(r["delivered"] for r in per_channel)
    attempts = sum(r["attempts"] for r in per_channel)
    out: dict[str, Any] = {
        "delivered": delivered,
        "attempts": attempts,
        "used_fallback": any(r.get("used_fallback") for r in per_channel),
        "detail": "; ".join(f"{r['channel']}: {r['detail']}" for r in per_channel) or f"notify.{severity} has no webhooks",
        "channels": per_channel,
    }
    if attempts:
        with METRICS_LOCK:
            key = (severity, "delivered" if delivered else "failed")
            DELIVERY_COUNTS[key] = DELIVERY_COUNTS.get(key, 0) + 1
    out.update({"severity": severity})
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

    # Group alerts by (severity, status, service)
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for a in alerts:
        if not isinstance(a, dict):
            continue
        labels = a.get("labels") or {}
        status = str(a.get("status") or payload.get("status") or "firing").lower()
        sev = normalize_severity(str(labels.get("severity") or "P1"))
        service = str(
            labels.get("project") or labels.get("resource") or labels.get("service") or labels.get("probe") or labels.get("job") or labels.get("container") or ""
        )
        if digest_buffers(cfg, sev):
            DIGEST.add(a, status, sev)
            continue
        grouped.setdefault((sev, status, service), []).append(a)
    if DIGEST.dirty:
        DIGEST.save()

    results: list[dict[str, Any]] = []
    for (sev, status, service), group_alerts in grouped.items():
        first = group_alerts[0]
        first_labels = first.get("labels") or {}
        first_ann = first.get("annotations") or {}
        alertname = str(first_labels.get("alertname") or "Alert")
        links: dict[str, str] = {}
        runbook = str(first_ann.get("runbook_url") or "").strip()
        if runbook:
            links["runbook"] = runbook
        if first_ann.get("url"):
            links["url"] = str(first_ann["url"])

        tag = "RESOLVED" if status == "resolved" else sev
        count_suffix = f" (+{len(group_alerts) - 1} more)" if len(group_alerts) > 1 else ""
        svc_part = f" [{service}]" if service else ""
        title = f"[{tag}]{svc_part} {alertname}{count_suffix}"

        lines = [f"**Source**: {source} | **Level**: {sev} | **Status**: {status.upper()}"]
        if first_labels.get("project") or first_labels.get("resource"):
            parts = [f"**{k.capitalize()}**: {U(first_labels[k])}" for k in ("project", "resource", "provider") if first_labels.get(k)]
            lines.append(" | ".join(parts))
        elif service:
            lines.append(f"**Service**: {U(service)}")
        if first_ann.get("used_by") and first_ann.get("used_by") != "-":
            lines.append(f"**影响项目**: {U(first_ann['used_by'])}")
        for idx, item in enumerate(group_alerts[:CARD_MAX_ALERTS], start=1):
            ann = item.get("annotations") or {}
            lbl = item.get("labels") or {}
            summary = ann.get("summary") or ann.get("title") or lbl.get("alertname") or "Alert"
            desc = ann.get("description") or ""
            inst = lbl.get("instance") or lbl.get("name") or ""
            inst_str = f" ({U(inst)})" if inst else ""
            lines.append(f"{idx}. **{U(summary)}**{inst_str}" + (f"\n   {U(desc)}" if desc else ""))
        if len(group_alerts) > CARD_MAX_ALERTS:
            lines.append(f"... and {len(group_alerts) - CARD_MAX_ALERTS} additional grouped alert(s).")

        res = deliver_reliable(
            cfg=cfg,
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

    def add(self, alert: dict[str, Any], status: str, severity: str) -> None:
        key = self.fingerprint(alert)
        now = time.time()
        labels = dict(alert.get("labels") or {})
        ann = dict(alert.get("annotations") or {})
        with self.lock:
            if status == "resolved":
                prev = self.firing.pop(key, None)
                if prev is not None:
                    self.resolved.append({"labels": labels, "annotations": ann, "resolved_at": now})
            else:
                prev = self.firing.get(key) or {}
                self.firing[key] = {
                    "labels": labels,
                    "annotations": ann,
                    "severity": severity,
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


def digest_buffers(cfg: dict[str, Any], severity: str) -> bool:
    d = cfg.get("digest") or {}
    if str(d.get("mode") or "off") != "relay":
        return False
    return severity in (d.get("severities") or ["P2"])


def _alert_line(item: dict[str, Any]) -> str:
    lbl = item.get("labels") or {}
    ann = item.get("annotations") or {}
    summary = ann.get("summary") or ann.get("title") or lbl.get("alertname") or "Alert"
    where = " / ".join(str(lbl[k]) for k in ("project", "resource") if lbl.get(k))
    url = str(ann.get("url") or "").strip()
    text = f"**{U(summary)}**" + (f" ({U(where)})" if where else "")
    return text + (f" [打开]({url})" if notify.safe_url(url) else "")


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
        lines.append(f"{idx}. {_alert_line(item)} — 自 {format_time(cfg, float(item.get('first_seen') or time.time()))}")
    if len(firing) > limit:
        lines.append(f"... 另有 {len(firing) - limit} 条，见 Alertmanager。")
    if resolved:
        names = sorted({str((r.get("labels") or {}).get("alertname") or "Alert") for r in resolved})
        lines.append("已恢复: " + ", ".join(U(n) for n in names[:10]) + (" ..." if len(names) > 10 else ""))
    title = f"[P2 汇总] {cfg.get('stack_name', 'keel-stack')}: {len(firing)} 条待处理"
    res = deliver_reliable(
        cfg=cfg,
        title=title,
        message="\n".join(lines),
        severity="P2",
        status="firing",
        links={},
        meta={"source": "digest", "reason": reason, "alertname": "P2Digest"},
        mention=False,   # a daily summary never pages anyone
    )
    if res.get("delivered"):
        with DIGEST.lock:
            DIGEST.resolved = []
            DIGEST.last_digest = time.time()
        DIGEST.save()
    res.update({"sent": True, "firing": len(firing), "resolved": len(resolved)})
    return res


def _digest_now(cfg: dict[str, Any]) -> datetime.datetime:
    return datetime.datetime.now(_zone(str((cfg.get("digest") or {}).get("timezone") or hub_timezone(cfg))))


def digest_due(cfg: dict[str, Any], now: datetime.datetime | None = None) -> bool:
    """True once per day, at or after digest.at (HH:MM) in digest.timezone."""
    d = cfg.get("digest") or {}
    now = now or _digest_now(cfg)
    hh, _, mm = str(d.get("at") or "09:00").partition(":")
    at = now.replace(hour=int(hh), minute=int(mm or 0), second=0, microsecond=0)
    return now >= at and DIGEST.last_digest_day != now.strftime("%Y-%m-%d")


def record_heartbeat(cfg: dict[str, Any], name: str) -> bool:
    if name not in (cfg.get("heartbeats") or {}):
        return False
    with DIGEST.lock:
        DIGEST.heartbeats[name] = time.time()
    DIGEST.save()
    return True


_LAST_WATCHDOG_PING = [0.0]


def deadman_url(cfg: dict[str, Any]) -> str:
    return os.environ.get("DEADMAN_HEARTBEAT_URL", "").strip() or str((cfg.get("deadman") or {}).get("heartbeat_url") or "").strip()


def record_watchdog(cfg: dict[str, Any]) -> dict[str, Any]:
    """Alertmanager's always-firing Watchdog reached us: Prometheus -> Alertmanager -> relay works.

    This is the only place the dead-man's switch is pinged (at most once a minute): when any
    link of the chain stops, the pings stop and the external switch alerts.
    """
    now = time.time()
    with DIGEST.lock:
        DIGEST.watchdog_last = now
    url = deadman_url(cfg)
    if not url or now - _LAST_WATCHDOG_PING[0] < 60:
        return {"ok": True, "pinged": False}
    _LAST_WATCHDOG_PING[0] = now
    try:
        req = urllib.request.Request(url, data=b"{}", headers={"Content-Type": "application/json", "User-Agent": "keel-stack-watchdog/1"}, method="POST")
        with notify.urlopen(req, timeout=10) as resp:
            _ = resp.read()
        with METRICS_LOCK:
            DEADMAN_COUNTS["ok"] += 1
        return {"ok": True, "pinged": True}
    except Exception as exc:
        with METRICS_LOCK:
            DEADMAN_COUNTS["failed"] += 1
        return {"ok": True, "pinged": False, "detail": f"deadman ping failed: {exc}"}


def alertmanager_auth_headers() -> dict[str, str]:
    """Basic auth for a hosted Alertmanager (Grafana Cloud); none for your own."""
    user, password = os.environ.get("ALERTMANAGER_USERNAME", ""), os.environ.get("ALERTMANAGER_PASSWORD", "")
    if not user and not password:
        return {}
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")}


# IMAP email source: polls a mailbox and feeds the same ingest path as POST /ingest/email.
IMAP_FACTORY: Any = imaplib.IMAP4_SSL


def _env(name: Any) -> str:
    return os.environ.get(str(name), "").strip() if name else ""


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
            results.append(process_ingest(cfg, "email", "email", raw, doc, {}, trusted=True))
    finally:
        try:
            conn.logout()
        except Exception:
            pass
    return results


# ---------------------------------------------------------------------------
# Background workers (P2 digest scheduler, IMAP poller). Started from the current config and
# restarted on /-/reload, so turning digest or IMAP on or off takes effect without a restart.
# ---------------------------------------------------------------------------
class Workers:
    def __init__(self) -> None:
        self.stop_event: threading.Event | None = None
        self.running: list[str] = []
        self.lock = threading.Lock()

    def apply(self, holder: ConfigHolder) -> list[str]:
        with self.lock:
            if self.stop_event:
                self.stop_event.set()
            self.stop_event = threading.Event()
            cfg = holder.get()
            self.running = []
            if str((cfg.get("digest") or {}).get("mode") or "off") == "relay":
                self._start("p2-digest", _digest_loop, holder)
            if ((cfg.get("ingest") or {}).get("imap") or {}).get("enabled"):
                self._start("imap-poll", _imap_loop, holder)
            return list(self.running)

    def _start(self, name: str, fn: Any, holder: ConfigHolder) -> None:
        threading.Thread(target=fn, args=(holder, self.stop_event), name=name, daemon=True).start()
        self.running.append(name)

    def stop(self) -> None:
        with self.lock:
            if self.stop_event:
                self.stop_event.set()
            self.running = []


WORKERS = Workers()


def _digest_loop(holder: ConfigHolder, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        try:
            cfg = holder.get()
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


def _imap_loop(holder: ConfigHolder, stop_event: threading.Event) -> None:
    while not stop_event.is_set():
        cfg = holder.get()
        try:
            poll_imap_once(cfg)
        except Exception as exc:
            sys.stderr.write(f"[alert-relay] IMAP poll failed: {exc}\n")
        stop_event.wait(max(30, int(((cfg.get("ingest") or {}).get("imap") or {}).get("interval_seconds") or 60)))


# Demo metric sources (hub.demo / resources.*.demo): Prometheus scrapes GET /demo/metrics/<name>;
# PUT the exposition text you want it to see. Only enabled when cfg["demo"] is true.
DEMO_METRICS: dict[str, str] = {}


def _count_ingest(mapping: str, result: str) -> None:
    with METRICS_LOCK:
        INGEST_COUNTS[(mapping, result)] = INGEST_COUNTS.get((mapping, result), 0) + 1


def process_ingest(
    cfg: dict[str, Any],
    kind: str,
    name: str,
    raw: bytes,
    payload: dict[str, Any],
    headers: dict[str, str],
    bearer: bool = False,
    query_token: bool = False,
    trusted: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Provider event -> mapping -> Alertmanager. Returns (http status, body).

    Authentication: a mapping that declares `verify` accepts only a valid signature (an empty
    secret rejects every event). A mapping without `verify` needs the ingest token in the
    Authorization header (`bearer`), or `?token=` when the mapping sets accept_query_token.
    `trusted` is for in-process sources (IMAP).
    """
    icfg = cfg.get("ingest") or {}
    env = dict(os.environ)
    mappings = [m for m in icfg.get("mappings") or [] if isinstance(m, dict)]
    candidates = [m for m in mappings if str(m.get("kind")) == kind and (kind != "webhook" or str(m.get("name") or "") == name)]
    mapping = ingest.match_mapping(mappings, kind, name, payload, headers)
    label = f"{kind}:{name}" if kind == "webhook" else "email"
    if mapping is None:
        signed = any(m.get("verify") and ingest.verify_request(m, raw, headers, env)[0] for m in candidates)
        if not (trusted or bearer or signed):
            _count_ingest(label, "rejected")
            return 401, {"ok": False, "error": "unauthorized"}
        _count_ingest(label, "ignored")
        return 202, {"ok": True, "accepted": False, "detail": "no mapping matched; ignored"}
    mlabel = f"{mapping.get('provider')}.{kind}"
    if mapping.get("verify"):
        absent = ingest.missing_secret(mapping, env)
        if absent:
            _count_ingest(mlabel, "rejected")
            sys.stderr.write(f"[alert-relay] ingest {mlabel}: rejected: signature secret {absent} is empty; set it in the relay environment\n")
            return 503, {"ok": False, "error": f"signature secret {absent} is not set on the relay; event rejected"}
        ok, detail = ingest.verify_request(mapping, raw, headers, env)
        if not ok:
            _count_ingest(mlabel, "rejected")
            return 401, {"ok": False, "error": detail}
    elif not (trusted or bearer or (query_token and mapping.get("accept_query_token") is True)):
        _count_ingest(mlabel, "rejected")
        return 401, {"ok": False, "error": f"unauthorized: send Authorization: Bearer <{INGEST_TOKEN_ENV}>"}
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
        with notify.urlopen(req, timeout=10) as resp:
            _ = resp.read()
    except Exception as exc:
        _count_ingest(mlabel, "error")
        sys.stderr.write(f"[alert-relay] ingest {mlabel}: Alertmanager unreachable: {exc}\n")
        return 502, {"ok": False, "error": f"Alertmanager unreachable: {exc}"}
    _count_ingest(mlabel, "accepted")
    return 200, {"ok": True, "accepted": True, "mapping": mlabel, "alert": alert}


def reload_config(holder: ConfigHolder) -> dict[str, Any]:
    """Re-read ALERT_RELAY_CONFIG, swap it in atomically, restart the background workers."""
    fresh = load_config()
    holder.set(fresh)
    workers = WORKERS.apply(holder)
    for problem in unsigned_mappings(fresh):
        sys.stderr.write(f"[alert-relay] WARNING: events will be rejected: {problem}\n")
    return {"ok": True, "config_sha256": CONFIG_STATE.get("sha256", ""), "workers": workers}


def make_handler(config: dict[str, Any] | ConfigHolder) -> type[http.server.BaseHTTPRequestHandler]:
    holder = _holder(config)
    # Tokens are read once; an unset token rejects every request it guards (fail closed).
    ingest_token = os.environ.get(INGEST_TOKEN_ENV, "").strip()
    admin_token = os.environ.get(ADMIN_TOKEN_ENV, "").strip()

    def bearer(handler: http.server.BaseHTTPRequestHandler, token: str) -> bool:
        header = str(handler.headers.get("Authorization", ""))
        return bool(token) and header.startswith("Bearer ") and hmac.compare_digest(header[len("Bearer "):].strip().encode("utf-8"), token.encode("utf-8"))

    def query(handler: http.server.BaseHTTPRequestHandler, token: str) -> bool:
        got = urllib.parse.parse_qs(urllib.parse.urlsplit(handler.path).query).get("token", [""])[0]
        return bool(token) and bool(got) and hmac.compare_digest(got.encode("utf-8"), token.encode("utf-8"))

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            line = re.sub(r"token=[^&\s\"]+", "token=***", fmt % args)  # never log a token
            sys.stderr.write(f"[alert-relay] {self.address_string()} - {line}\n")

        def _send_json(self, code: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_text(self, body: str) -> None:
            raw = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _require(self, token: str, label: str) -> bool:
            if bearer(self, token):
                return True
            self._send_json(401, {"error": f"unauthorized: send Authorization: Bearer <{label}>"})
            return False

        def do_GET(self) -> None:
            cfg = holder.get()
            path = urllib.parse.urlsplit(self.path).path
            if path in ("/healthz", "/readyz"):
                with METRICS_LOCK:
                    total = sum(DELIVERY_COUNTS.values())
                self._send_json(200, {
                    "status": "ok",
                    "service": "alert-relay",
                    "stack": cfg.get("stack_name", "keel-stack"),
                    "uptime_seconds": round(time.time() - START_TIME, 2),
                    "deliveries_processed": total,
                    "config_sha256": CONFIG_STATE.get("sha256", ""),
                })
                return
            if path.startswith("/heartbeat/"):
                self._heartbeat(cfg, path)
                return
            if path == "/metrics":
                if self._require(admin_token, ADMIN_TOKEN_ENV):
                    self._send_text(render_metrics(cfg))
                return
            if path.startswith("/demo/metrics/") and cfg.get("demo"):
                if self._require(admin_token, ADMIN_TOKEN_ENV):
                    self._send_text(DEMO_METRICS.get(path[len("/demo/metrics/"):].strip("/"), ""))
                return
            if path == "/digest":
                if not self._require(admin_token, ADMIN_TOKEN_ENV):
                    return
                with DIGEST.lock:
                    items = [{"labels": v.get("labels"), "first_seen": v.get("first_seen")} for v in DIGEST.firing.values()]
                    body_d = {"mode": (cfg.get("digest") or {}).get("mode", "off"), "firing": items, "resolved_since_last": len(DIGEST.resolved), "last_digest": DIGEST.last_digest}
                self._send_json(200, body_d)
                return
            self._send_json(404, {"error": "not found"})

        def _heartbeat(self, cfg: dict[str, Any], path: str) -> None:
            if not self._require(ingest_token, INGEST_TOKEN_ENV):
                return
            name = path[len("/heartbeat/"):].strip("/")
            if record_heartbeat(cfg, name):
                self._send_json(200, {"ok": True, "heartbeat": name})
            else:
                self._send_json(404, {"error": f"unknown heartbeat {name!r}; declare it in stack.yml projects.*.heartbeats"})

        def do_PUT(self) -> None:
            self.do_POST()

        def _read_body(self) -> bytes | None:
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                length = -1
            if length < 0:
                self._send_json(400, {"error": "invalid Content-Length"})
                return None
            if length > MAX_BODY_BYTES:
                self._send_json(413, {"error": f"payload exceeds {MAX_BODY_BYTES} bytes"})
                return None
            return self.rfile.read(length) if length > 0 else b"{}"

        def do_POST(self) -> None:
            cfg = holder.get()
            path = urllib.parse.urlsplit(self.path).path
            if path.startswith("/heartbeat/"):
                self._heartbeat(cfg, path)
                return
            admin_paths = path in ("/-/reload", "/digest/flush") or (path.startswith("/demo/metrics/") and bool(cfg.get("demo")))
            ingest_paths = path in ("/webhook/alertmanager", "/webhook/grafana", "/webhook/watchdog")
            if not (admin_paths or ingest_paths or path.startswith("/ingest/")):
                self._send_json(404, {"error": "not found"})
                return
            if admin_paths and not self._require(admin_token, ADMIN_TOKEN_ENV):
                return
            if ingest_paths and not self._require(ingest_token, INGEST_TOKEN_ENV):
                return
            if path == "/-/reload":
                try:
                    self._send_json(200, reload_config(holder))
                except (OSError, ValueError) as exc:
                    self._send_json(500, {"ok": False, "error": f"config not reloaded: {exc}"})
                return
            if path == "/digest/flush":
                self._send_json(200, send_digest(cfg, reason="manual"))
                return
            raw = self._read_body()
            if raw is None:
                return
            if path.startswith("/demo/metrics/"):
                DEMO_METRICS[path[len("/demo/metrics/"):].strip("/")] = raw.decode("utf-8", errors="replace")
                self._send_json(200, {"ok": True})
                return
            headers = {k: v for k, v in self.headers.items()}
            auth = {"bearer": bearer(self, ingest_token), "query_token": query(self, ingest_token)}
            ctype = str(self.headers.get("Content-Type", "")).split(";")[0].strip().lower()
            if path == "/ingest/email" and ctype in ("message/rfc822", "text/plain"):
                code, out = process_ingest(cfg, "email", "email", raw, ingest.parse_raw_email(raw), headers, **auth)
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
                code, out = process_ingest(cfg, kind, name, raw, body, headers, **auth)
                self._send_json(code, out)
                return
            if path == "/webhook/watchdog":
                self._send_json(200, record_watchdog(cfg))
                return
            results = process_webhook(cfg, path.rsplit("/", 1)[1], body)
            all_ok = all(r.get("delivered") for r in results) if results else True
            self._send_json(200 if all_ok else 502, {"ok": all_ok, "results": results})

    return Handler


def render_metrics(cfg: dict[str, Any]) -> str:
    lines = [
        "# HELP keel_alert_relay_up Alert relay liveness.",
        "# TYPE keel_alert_relay_up gauge",
        "keel_alert_relay_up 1",
        "# HELP keel_alert_relay_deliveries_total Total alert relay delivery outcomes.",
        "# TYPE keel_alert_relay_deliveries_total counter",
    ]
    with METRICS_LOCK:
        for (sev, st), cnt in sorted(DELIVERY_COUNTS.items()):
            lines.append(f'keel_alert_relay_deliveries_total{{severity="{sev}",status="{st}"}} {cnt}')
        for st, cnt in sorted(DEADMAN_COUNTS.items()):
            lines.append(f'keel_alert_relay_deadman_pings_total{{status="{st}"}} {cnt}')
        for (sev, ch, st), cnt in sorted(CHANNEL_COUNTS.items()):
            lines.append(f'keel_alert_relay_channel_deliveries_total{{severity="{sev}",channel="{ch}",status="{st}"}} {cnt}')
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
    return "\n".join(lines) + "\n"


def main() -> int:
    problems = token_problems()
    if problems:
        for p in problems:
            sys.stderr.write(f"[alert-relay] refusing to start: {p}\n")
        return 2
    if os.environ.get(LEGACY_TOKEN_ENV, "").strip():
        sys.stderr.write(f"[alert-relay] WARNING: {LEGACY_TOKEN_ENV} is ignored since v0.10.0; remove it\n")
    holder = ConfigHolder(load_config())
    cfg = holder.get()
    for problem in unsigned_mappings(cfg):
        sys.stderr.write(f"[alert-relay] WARNING: events will be rejected: {problem}\n")
    host = os.environ.get("ALERT_RELAY_HOST", "0.0.0.0")
    port = int(os.environ.get("ALERT_RELAY_PORT", "9095"))
    DIGEST.load(str(cfg.get("state_file") or os.environ.get("ALERT_RELAY_STATE_FILE", "")))
    WORKERS.apply(holder)

    server = http.server.ThreadingHTTPServer((host, port), make_handler(holder))

    def _shutdown(_signum: int, _frame: Any) -> None:
        WORKERS.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    sys.stderr.write(f"[alert-relay] listening on {host}:{port}\n")
    try:
        server.serve_forever()
    finally:
        WORKERS.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
