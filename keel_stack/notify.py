from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any


def sign_feishu(payload: dict[str, Any], sign_secret: str, timestamp: int | None = None) -> dict[str, Any]:
    out = dict(payload)
    secret = (sign_secret or "").strip()
    if not secret:
        return out
    ts = str(int(time.time()) if timestamp is None else int(timestamp))
    sig_key = f"{ts}\n{secret}".encode("utf-8")
    sig = base64.b64encode(hmac.new(sig_key, b"", digestmod=hashlib.sha256).digest()).decode("utf-8")
    out["timestamp"] = ts
    out["sign"] = sig
    return out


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


def severity_color(severity: str, status: str = "firing") -> str:
    if status.lower() == "resolved":
        return "green"
    sev = severity.strip().upper()
    if sev in ("P0", "CRITICAL"):
        return "red"
    if sev in ("P1", "WARNING", "HIGH"):
        return "orange"
    return "blue"


def build_payload(
    provider: str,
    title: str,
    message: str,
    severity: str = "P0",
    event: str = "alert",
    color: str = "red",
    sign_secret: str = "",
    links: dict[str, str] | None = None,
    meta: dict[str, Any] | None = None,
    routing_key: str = "",
) -> dict[str, Any]:
    prov = provider.strip().lower()
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    link_map = links or {}
    meta_map = meta or {}

    link_md_parts: list[str] = []
    if link_map.get("grafana"):
        link_md_parts.append(f"[Grafana 5m现场]({link_map['grafana']})")
    if link_map.get("loki"):
        link_md_parts.append(f"[Loki 日志]({link_map['loki']})")
    if link_map.get("tempo"):
        link_md_parts.append(f"[Tempo 链路]({link_map['tempo']})")
    if link_map.get("issue"):
        link_md_parts.append(f"[Sentry Issue]({link_map['issue']})")
    if link_map.get("runbook"):
        link_md_parts.append(f"[Runbook]({link_map['runbook']})")
    links_line = " | ".join(link_md_parts)
    full_message = f"{message}\n\n**快速排查**: {links_line}" if links_line else message

    if prov == "feishu":
        elements: list[dict[str, Any]] = [
            {"tag": "markdown", "content": full_message},
        ]
        if link_map:
            actions: list[dict[str, Any]] = []
            labels = {
                "grafana": "Grafana 现场",
                "loki": "Loki 日志",
                "tempo": "Tempo 链路",
                "issue": "Sentry Issue",
                "runbook": "Runbook",
            }
            for key in ("issue", "grafana", "loki", "tempo", "runbook"):
                if link_map.get(key):
                    actions.append(
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": labels[key]},
                            "type": "primary" if key == "grafana" else "default",
                            "url": link_map[key],
                        }
                    )
            if actions:
                elements.append({"tag": "action", "actions": actions})
        card_payload: dict[str, Any] = {
            "msg_type": "interactive",
            "card": {
                "config": {"wide_screen_mode": True},
                "header": {
                    "title": {"tag": "plain_text", "content": title},
                    "template": color,
                },
                "elements": elements,
            },
        }
        return sign_feishu(card_payload, sign_secret)

    if prov == "slack":
        return {
            "text": f"{title}\n{full_message}",
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": title[:150]}},
                {"type": "section", "text": {"type": "mrkdwn", "text": full_message}},
            ],
        }

    if prov == "pagerduty":
        pd_sev = "critical" if severity.upper() in ("P0", "CRITICAL") else (
            "warning" if severity.upper() in ("P1", "WARNING") else "info"
        )
        return {
            "routing_key": routing_key,
            "event_action": "resolve" if meta_map.get("status") == "resolved" else "trigger",
            "dedup_key": str(meta_map.get("dedup_key") or f"keel-stack-{event}-{title[:64]}"),
            "payload": {
                "summary": title[:1024],
                "source": str(meta_map.get("service") or "keel-stack"),
                "severity": pd_sev,
                "timestamp": now_iso,
                "custom_details": {
                    "message": message,
                    "links": link_map,
                    **meta_map,
                },
            },
        }

    # Generic webhook / alertmanager
    return {
        "event": event,
        "severity": severity,
        "title": title,
        "message": message,
        "links": link_map,
        "meta": meta_map,
        "timestamp": now_iso,
    }


def validate_receipt(provider: str, status: int, body: str) -> tuple[bool, bool, str]:
    """Return (ok, retryable, detail).

    Strict Feishu verification: HTTP 2xx must contain JSON with code==0 or StatusCode==0.
    HTTP 429, 5xx, and Feishu non-zero error codes are marked retryable so transient
    throttling/gateway errors retry with exponential backoff before failing over.
    """
    prov = provider.strip().lower()
    if status == 429 or status >= 500:
        return False, True, f"HTTP {status}: {body[:200]}"
    if status < 200 or status >= 300:
        return False, False, f"HTTP {status}: {body[:200]}"

    if prov == "feishu":
        try:
            parsed = json.loads(body) if body.strip() else {}
        except json.JSONDecodeError:
            return False, True, f"Feishu returned non-JSON on HTTP {status}: {body[:200]}"
        if not isinstance(parsed, dict):
            return False, True, f"Feishu returned unexpected JSON on HTTP {status}: {body[:200]}"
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

    if prov == "pagerduty":
        try:
            parsed = json.loads(body) if body.strip() else {}
            if isinstance(parsed, dict) and parsed.get("status") not in (None, "success"):
                return False, True, f"PagerDuty status={parsed.get('status')}: {body[:200]}"
        except json.JSONDecodeError:
            pass
        return True, False, f"HTTP {status} (pagerduty ok)"

    return True, False, f"HTTP {status}"


def send_reliable(
    provider: str,
    primary_url: str,
    fallback_url: str,
    sign_secret: str,
    title: str,
    message: str,
    severity: str = "P0",
    event: str = "alert",
    color: str = "red",
    links: dict[str, str] | None = None,
    meta: dict[str, Any] | None = None,
    retries: int = 3,
    retry_delay: float = 2.0,
    timeout: float = 10.0,
    routing_key: str = "",
    user_agent: str = "keel-stack-notify/1",
) -> dict[str, Any]:
    retries = max(1, int(retries))
    retry_delay = max(0.0, float(retry_delay))
    primary = (primary_url or "").strip()
    fallback = (fallback_url or "").strip()

    if not primary and not fallback:
        return {
            "delivered": False,
            "attempts": 0,
            "used_fallback": False,
            "detail": "no webhook URL configured (primary and fallback are empty)",
        }

    def post_one(url: str, card_title: str, card_message: str) -> tuple[bool, int, str]:
        last_detail = ""
        for attempt in range(1, retries + 1):
            payload = build_payload(
                provider=provider,
                title=card_title,
                message=card_message,
                severity=severity,
                event=event,
                color=color,
                sign_secret=sign_secret,
                links=links,
                meta=meta,
                routing_key=routing_key,
            )
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": user_agent},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    status = resp.getcode()
                    body = resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as exc:
                status = exc.code
                body = exc.read().decode("utf-8", errors="replace")
            except Exception as exc:
                last_detail = f"network error: {exc}"
                if attempt < retries and retry_delay > 0:
                    time.sleep(retry_delay * (2 ** (attempt - 1)))
                continue

            ok, retryable, detail = validate_receipt(provider, status, body)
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

    return {
        "delivered": delivered,
        "attempts": total_attempts,
        "used_fallback": used_fallback,
        "detail": final_detail,
    }
