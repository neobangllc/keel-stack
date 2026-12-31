"""Notification hub ingest engine: provider events -> Alertmanager alerts.

Standard library only. `keel-stack build` converts the YAML mapping files into
JSON inside the relay config, and copies this module next to alert-relay as
keel_ingest.py (like keel_notify.py), so the relay image stays dependency-free.

A mapping says, for one provider and one input kind (webhook or email):
- which requests it accepts (`match`) and how to verify them (`verify`);
- how to build the alert: alertname, severity (+ rules), labels, annotations;
- when the alert ends (`resolve.when` -> endsAt=now, otherwise now + `resolve.after`).

The engine never sends notifications. It returns Alertmanager alerts; the relay
POSTs them to Alertmanager's /api/v2/alerts, which groups, dedups, inhibits and
routes them back to the relay's /webhook/alertmanager.
"""
from __future__ import annotations

import datetime
import email
import email.policy
import email.utils
import fnmatch
import hashlib
import hmac
import re
import time
from typing import Any

SEVERITIES = ("P0", "P1", "P2")
_DURATION_RE = re.compile(r"^\s*(\d+)\s*([smhdw])\s*$")
_DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_PATH_TOKEN_RE = re.compile(r"\.([A-Za-z_][A-Za-z0-9_\-]*)|\[(\d+)\]|\[['\"]([^'\"]+)['\"]\]")
_TEMPLATE_RE = re.compile(r"\{\{\s*([^}]+?)\s*\}\}")


def parse_duration(value: Any, default: float = 0.0) -> float:
    """'30m' / '24h' / '7d' -> seconds."""
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return float(value)
    m = _DURATION_RE.match(str(value))
    if not m:
        raise ValueError(f"invalid duration {value!r} (use e.g. 30m, 24h, 7d)")
    return float(int(m.group(1)) * _DURATION_UNITS[m.group(2)])


def jsonpath(doc: Any, path: str) -> Any:
    """Minimal JSONPath: $.a.b, $.a[0].b, $['a-b']. Returns None when absent."""
    path = str(path).strip()
    if not path.startswith("$"):
        path = "$." + path
    rest = path[1:]
    cur = doc
    pos = 0
    while pos < len(rest):
        m = _PATH_TOKEN_RE.match(rest, pos)
        if not m:
            raise ValueError(f"unsupported JSONPath {path!r}")
        key, idx, quoted = m.group(1), m.group(2), m.group(3)
        if idx is not None:
            if not isinstance(cur, list) or int(idx) >= len(cur):
                return None
            cur = cur[int(idx)]
        else:
            k = key if key is not None else quoted
            if not isinstance(cur, dict) or k not in cur:
                return None
            cur = cur[k]
        pos = m.end()
    return cur


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return ""
    return str(value)


def render_template(template: str, doc: Any) -> str:
    def sub(m: re.Match[str]) -> str:
        expr = m.group(1).strip()
        return _text(jsonpath(doc, expr if expr.startswith("$") else f"$.{expr}"))

    return _TEMPLATE_RE.sub(sub, str(template))


def resolve_value(spec: Any, doc: Any, lookups: dict[str, dict[str, str]] | None = None) -> str:
    """A label / annotation value from its spec.

    spec forms: "literal" | {value} | {jsonpath} | {template} | {from: field(s), regex}
    plus optional {lookup: name | [names]} (applied in order; a miss keeps the value, or uses
    `lookup_miss`), {map: {...}} (+ `map_default` for unmapped values), {default}, {max_chars}.
    """
    if not isinstance(spec, dict):
        return _text(spec)
    out = ""
    if "value" in spec:
        out = render_template(_text(spec["value"]), doc)
    elif "jsonpath" in spec:
        out = _text(jsonpath(doc, spec["jsonpath"]))
    elif "template" in spec:
        out = render_template(spec["template"], doc)
    elif "from" in spec:
        fields = spec["from"] if isinstance(spec["from"], list) else [spec["from"]]
        regex = spec.get("regex")
        for f in fields:
            val = _text(jsonpath(doc, f"$.{f}"))
            if not val:
                continue
            if regex:
                m = re.search(str(regex), val)
                if m:
                    out = m.group("value") if "value" in m.groupdict() else (m.group(1) if m.groups() else m.group(0))
                    break
            else:
                out = val
                break
    if out and spec.get("lookup"):
        # A miss keeps the raw value (an unknown Sentry project still names itself), unless
        # `lookup_miss` says what to use instead (a template over the event).
        names = spec["lookup"] if isinstance(spec["lookup"], list) else [spec["lookup"]]
        for i, name in enumerate(names):
            table = (lookups or {}).get(str(name)) or {}
            if out in table:
                out = _text(table[out])
            else:
                if i == 0 and "lookup_miss" in spec:
                    out = render_template(_text(spec["lookup_miss"]), doc)
                    break
                if "map_default" in spec:
                    out = ""
                    break
    if out and isinstance(spec.get("map"), dict):
        if out in spec["map"]:
            out = _text(spec["map"][out])
        elif "map_default" in spec:
            out = _text(spec["map_default"])
    elif not out and "map_default" in spec:
        out = _text(spec["map_default"])
    if not out and "default" in spec:
        out = _text(spec["default"])
    max_chars = spec.get("max_chars")
    if out and max_chars:
        n = int(max_chars)
        if len(out) > n:
            out = out[: max(0, n - 1)] + "…"
    return out


def _any_substring(haystack: str, needles: list[Any]) -> bool:
    h = haystack.lower()
    return any(str(n).lower() in h for n in needles or [])


def condition_matches(cond: dict[str, Any] | None, doc: Any, headers: dict[str, str] | None = None) -> bool:
    """All given keys must match. Keys: jsonpath, jsonpath_not, same, header, from, subject_any, text_any, require_auth."""
    if not cond:
        return True
    hdrs = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    for path, allowed in (cond.get("jsonpath") or {}).items():
        vals = allowed if isinstance(allowed, list) else [allowed]
        if _text(jsonpath(doc, path)) not in [_text(v) for v in vals]:
            return False
    for path, banned in (cond.get("jsonpath_not") or {}).items():
        vals = banned if isinstance(banned, list) else [banned]
        if _text(jsonpath(doc, path)) in [_text(v) for v in vals]:
            return False
    for pair in cond.get("same") or []:  # two fields of the event must be equal (and non-empty)
        a, b = (_text(jsonpath(doc, p)) for p in pair)
        if not a or a != b:
            return False
    for name, want in (cond.get("header") or {}).items():
        vals = want if isinstance(want, list) else [want]
        if hdrs.get(str(name).lower(), "") not in [str(v) for v in vals]:
            return False
    if cond.get("from"):
        sender = _sender_address(_text(jsonpath(doc, "$.from")))
        globs = cond["from"] if isinstance(cond["from"], list) else [cond["from"]]
        if not any(fnmatch.fnmatch(sender, str(g).lower()) for g in globs):
            return False
    if cond.get("subject_any") and not _any_substring(_text(jsonpath(doc, "$.subject")), cond["subject_any"]):
        return False
    if cond.get("text_any") and not _any_substring(_text(jsonpath(doc, "$.text")), cond["text_any"]):
        return False
    if cond.get("require_auth"):
        auth = _text(jsonpath(doc, "$.auth")).lower()
        if not all(str(a).lower() in auth for a in cond["require_auth"]):
            return False
    return True


def _sender_address(raw: str) -> str:
    m = re.search(r"<([^>]+)>", raw)
    return (m.group(1) if m else raw).strip().lower()


def signature_secret_env(mapping: dict[str, Any]) -> str:
    """Environment variable holding the signing secret of a mapping that declares `verify` ("" if none)."""
    for spec in (mapping.get("verify") or {}).values():
        if isinstance(spec, dict) and spec.get("secret_env"):
            return str(spec["secret_env"])
    return ""


def missing_secret(mapping: dict[str, Any], secrets: dict[str, str]) -> str:
    """The secret variable a mapping's `verify` needs but the environment leaves empty ("" when fine)."""
    if not mapping.get("verify"):
        return ""
    env = signature_secret_env(mapping)
    if not env:
        return "<verify.*.secret_env>"
    return "" if str(secrets.get(env, "") or "").strip() else env


def verify_request(mapping: dict[str, Any], raw: bytes, headers: dict[str, str], secrets: dict[str, str], now: float | None = None) -> tuple[bool, str]:
    """Check the provider signature a mapping declares. Fail closed: an empty secret rejects the event."""
    v = mapping.get("verify") or {}
    if not v:
        return True, "no signature configured"
    absent = missing_secret(mapping, secrets)
    if absent:
        return False, f"signature secret {absent} is not set; event rejected"
    hdrs = {str(k).lower(): str(val) for k, val in headers.items()}
    if "hmac_sha256" in v:
        spec = v["hmac_sha256"]
        secret = secrets.get(str(spec.get("secret_env") or ""), "")
        got = hdrs.get(str(spec.get("header") or "").lower(), "")
        want = str(spec.get("prefix") or "") + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        return (hmac.compare_digest(got, want), "hmac ok" if hmac.compare_digest(got, want) else "bad hmac signature")
    if "timestamped_hmac_sha256" in v:
        # Header "t=<unix>,v1=<hex>"; signed text "<t>.<body>" (the scheme Stripe uses).
        spec = v["timestamped_hmac_sha256"]
        secret = secrets.get(str(spec.get("secret_env") or ""), "")
        header = hdrs.get(str(spec.get("header") or "").lower(), "")
        parts: dict[str, list[str]] = {}
        for item in header.split(","):
            k, _, val = item.strip().partition("=")
            parts.setdefault(k, []).append(val)
        ts = (parts.get("t") or [""])[0]
        if not ts.isdigit():
            return False, "missing signature timestamp"
        tolerance = parse_duration(spec.get("tolerance"), 300.0)
        if abs((now or time.time()) - int(ts)) > tolerance:
            return False, "signature timestamp outside tolerance"
        want = hmac.new(secret.encode("utf-8"), ts.encode("utf-8") + b"." + raw, hashlib.sha256).hexdigest()
        ok = any(hmac.compare_digest(want, sig) for sig in parts.get("v1", []))
        return ok, "signature ok" if ok else "bad signature"
    return False, f"unknown verify method {sorted(v)}"


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_alert(mapping: dict[str, Any], doc: Any, lookups: dict[str, dict[str, str]] | None = None, now: float | None = None) -> dict[str, Any]:
    """One Alertmanager alert (labels, annotations, startsAt, endsAt) from an accepted event."""
    now = time.time() if now is None else now
    spec = mapping.get("alert") or {}
    alertname = resolve_value(spec.get("alertname", "ProviderEvent"), doc, lookups) or "ProviderEvent"
    sev_spec = spec.get("severity") or "P1"
    severity = (resolve_value(sev_spec, doc, lookups) if isinstance(sev_spec, dict) else str(sev_spec)).upper()
    if severity not in SEVERITIES:
        severity = "P1"
    for rule in spec.get("severity_rules") or []:
        if condition_matches(rule.get("when"), doc):
            if rule.get("severity"):
                severity = str(rule["severity"]).upper()
            if rule.get("alertname"):
                alertname = resolve_value(rule["alertname"], doc, lookups) or alertname
            break
    if severity not in SEVERITIES:
        severity = "P1"
    labels: dict[str, str] = {}
    for key, vspec in (spec.get("labels") or {}).items():
        val = resolve_value(vspec, doc, lookups)
        if val:
            labels[str(key)] = val
    labels.setdefault("provider", str(mapping.get("provider") or "unknown"))
    labels.setdefault("signal", "event")
    labels["alertname"] = alertname
    labels["severity"] = severity
    annotations: dict[str, str] = {}
    for key, vspec in (spec.get("annotations") or {}).items():
        val = resolve_value(vspec, doc, lookups)
        if val:
            annotations[str(key)] = val
    resolve = mapping.get("resolve") or {}
    resolved = bool(resolve.get("when")) and condition_matches(resolve.get("when"), doc)
    ends = now if resolved else now + parse_duration(resolve.get("after"), 86400.0)
    alert = {"labels": labels, "annotations": annotations, "endsAt": _iso(ends)}
    if not resolved:
        alert["startsAt"] = _iso(now)
    return alert


def match_mapping(mappings: list[dict[str, Any]], kind: str, name: str, doc: Any, headers: dict[str, str] | None = None) -> dict[str, Any] | None:
    """First mapping of this kind (and webhook name) whose `match` accepts the event."""
    for m in mappings:
        if str(m.get("kind")) != kind:
            continue
        if kind == "webhook" and str(m.get("name") or "") != name:
            continue
        if condition_matches(m.get("match"), doc, headers):
            return m
    return None


def validate_mapping(m: dict[str, Any]) -> list[str]:
    """Static problems in one mapping (used by `keel-stack build` / `check`)."""
    errs: list[str] = []
    label = f"mapping {m.get('provider', '?')}.{m.get('kind', '?')}"
    if m.get("kind") not in ("webhook", "email"):
        errs.append(f"{label}: kind must be webhook or email")
    if m.get("kind") == "webhook" and not re.match(r"^[a-z0-9][a-z0-9_-]*$", str(m.get("name") or "")):
        errs.append(f"{label}: webhook mappings need a name (served at /ingest/<name>)")
    alert = m.get("alert") or {}
    sev_spec = alert.get("severity") or "P1"
    if isinstance(sev_spec, dict):
        outcomes = [str(v).upper() for v in (sev_spec.get("map") or {}).values()] + ([str(sev_spec["map_default"]).upper()] if "map_default" in sev_spec else [])
        if not outcomes or any(o not in SEVERITIES for o in outcomes):
            errs.append(f"{label}: a computed severity needs map / map_default values among P0/P1/P2")
    elif str(sev_spec).upper() not in SEVERITIES:
        errs.append(f"{label}: severity must be one of P0/P1/P2")
    for r in alert.get("severity_rules") or []:
        if r.get("severity") and str(r["severity"]).upper() not in SEVERITIES:
            errs.append(f"{label}: severity_rules severity must be P0/P1/P2")
    try:
        parse_duration((m.get("resolve") or {}).get("after"), 0)
    except ValueError as exc:
        errs.append(f"{label}: {exc}")
    if "accept_query_token" in m:
        if not isinstance(m["accept_query_token"], bool):
            errs.append(f"{label}: accept_query_token must be true or false")
        elif m["accept_query_token"] and m.get("verify"):
            errs.append(f"{label}: accept_query_token is only for senders without a signature; this mapping declares verify")
    if m.get("verify") and not signature_secret_env(m):
        errs.append(f"{label}: verify needs secret_env (the variable holding the signing secret)")
    for key in (alert.get("labels") or {}):
        if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", str(key)):
            errs.append(f"{label}: invalid label name {key!r}")
    return errs


EMAIL_TEXT_MAX = 20000


def parse_raw_email(raw: bytes) -> dict[str, str]:
    """RFC 5322 message -> the unified email ingest body (from, subject, text, received_at, auth)."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    text = ""
    body = msg.get_body(preferencelist=("plain", "html")) if msg.is_multipart() else msg
    if body is not None:
        try:
            text = body.get_content()
        except (LookupError, KeyError, UnicodeDecodeError):
            payload = body.get_payload(decode=True) or b""
            text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload)
        if body.get_content_subtype() == "html":
            text = re.sub(r"<[^>]+>", " ", text)
    received = ""
    if msg.get("Date"):
        try:
            received = email.utils.parsedate_to_datetime(str(msg["Date"])).astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError):
            received = ""
    return {
        "from": str(msg.get("From") or ""),
        "subject": str(msg.get("Subject") or ""),
        "text": re.sub(r"\s+\n", "\n", text or "")[:EMAIL_TEXT_MAX],
        "received_at": received,
        "auth": " ".join(str(v) for v in msg.get_all("Authentication-Results") or []),
    }


def normalize_email_body(body: dict[str, Any]) -> dict[str, str]:
    """Unified email ingest body. Any email source (Worker, IMAP, forwarding service) produces this."""
    return {
        "from": _text(body.get("from")),
        "subject": _text(body.get("subject")),
        "text": _text(body.get("text"))[:EMAIL_TEXT_MAX],
        "received_at": _text(body.get("received_at")),
        "auth": _text(body.get("auth")),
    }
