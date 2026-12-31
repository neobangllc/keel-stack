#!/usr/bin/env python3
"""Notification hub: ingest engine, event-mapping conformance, and alert-relay hub endpoints.

- every mapping in keel_stack/hub/mappings/ must pass its own `examples` and produce the
  unified event model (labels provider / severity / alertname, annotation title, firing/resolved);
- alert-relay: /ingest/<name> and /ingest/email -> Alertmanager API (mocked), several webhooks per
  level, P2 digest buffered to a state file and flushed (time zone, no mentions), heartbeats,
  watchdog (the only dead-man ping), ingest auth (signature or bearer, fail closed), external
  text escaped on cards, atomic reload under load, workers restarted on reload.
No external service is contacted.
"""
from __future__ import annotations

import glob
import hashlib
import hmac
import http.server
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "services" / "alert-relay"))

from keel_stack import ingest  # noqa: E402
import app as relay_app  # noqa: E402

PASSED = 0
FAILED = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name} :: {detail}", file=sys.stderr)


class Recorder:
    """Mock Alertmanager (/api/v2/alerts) + mock channel webhooks, recording every request."""

    def __init__(self, answer=None) -> None:
        self.requests: list[dict] = []
        self.answer = answer or (lambda path: (200, '{"code": 0}'))
        rec = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(n)
                try:
                    parsed = json.loads(body or b"null")
                except json.JSONDecodeError:
                    parsed = body.decode()
                rec.requests.append({"path": self.path, "body": parsed})
                status, text = rec.answer(self.path)
                raw = text.encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def paths(self, prefix: str) -> list[dict]:
        return [r for r in self.requests if r["path"].startswith(prefix)]


def load_mappings() -> list[dict]:
    return [yaml.safe_load(open(p, encoding="utf-8")) for p in sorted(glob.glob(str(REPO_ROOT / "keel_stack" / "hub" / "mappings" / "*.yml")))]


def section_engine() -> None:
    print("\n[1] Ingest engine")
    doc = {"a": {"b": [{"c": "x"}]}, "t": "invoice.paid", "k-y": 1}
    check("jsonpath dot / index", ingest.jsonpath(doc, "$.a.b[0].c") == "x")
    check("jsonpath missing -> None", ingest.jsonpath(doc, "$.a.z") is None)
    check("jsonpath quoted key", ingest.jsonpath(doc, "$['k-y']") == 1)
    check("template", ingest.render_template("type={{ $.t }}", doc) == "type=invoice.paid")
    check("value map", ingest.resolve_value({"jsonpath": "$.t", "map": {"invoice.paid": "Paid"}}, doc) == "Paid")
    check("lookup hit", ingest.resolve_value({"value": "ref1", "lookup": "L"}, doc, {"L": {"ref1": "db"}}) == "db")
    check("lookup miss keeps raw value", ingest.resolve_value({"value": "ref2", "lookup": "L"}, doc, {"L": {}}) == "ref2")
    check("default when empty", ingest.resolve_value({"jsonpath": "$.nope", "default": "d"}, doc) == "d")
    check("max_chars", ingest.resolve_value({"value": "abcdef", "max_chars": 4}, doc) == "abc…")
    check("regex named group", ingest.resolve_value({"from": "s", "regex": r"(?P<value>\d+)%"}, {"s": "at 85% now"}) == "85")
    check("durations", ingest.parse_duration("24h") == 86400 and ingest.parse_duration("30m") == 1800)
    email = {"from": "Supabase <NoReply@supabase.com>", "subject": "Disk almost full", "text": "", "auth": "dkim=pass"}
    check("email from glob (display name, case)", ingest.condition_matches({"from": ["*@supabase.com"]}, email))
    check("email subject_any", ingest.condition_matches({"subject_any": ["disk"]}, email))
    check("email require_auth", ingest.condition_matches({"require_auth": ["dkim=pass"]}, email))
    check("email sender mismatch", not ingest.condition_matches({"from": ["*@other.com"]}, email))
    # signatures
    secret, body = "s3cret", b'{"x":1}'
    good = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    m = {"verify": {"hmac_sha256": {"header": "X-Sig", "secret_env": "SIG"}}}
    check("hmac ok", ingest.verify_request(m, body, {"X-Sig": good}, {"SIG": secret})[0])
    check("hmac bad", not ingest.verify_request(m, body, {"X-Sig": "00"}, {"SIG": secret})[0])
    check("empty secret rejects (fail closed)", ingest.verify_request(m, body, {"X-Sig": good}, {})[0] is False
          and "SIG is not set" in ingest.verify_request(m, body, {"X-Sig": good}, {"SIG": ""})[1])
    check("missing_secret names the empty variable", ingest.missing_secret(m, {}) == "SIG" and ingest.missing_secret(m, {"SIG": "x"}) == "")
    check("timestamped hmac with empty secret rejects", not ingest.verify_request({"verify": {"timestamped_hmac_sha256": {"header": "X-TS", "secret_env": "SIG"}}}, body, {}, {})[0])
    ts = str(int(time.time()))
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    m2 = {"verify": {"timestamped_hmac_sha256": {"header": "X-TS", "secret_env": "SIG", "tolerance": "5m"}}}
    check("timestamped hmac ok", ingest.verify_request(m2, body, {"X-TS": f"t={ts},v1={sig}"}, {"SIG": secret})[0])
    mp = {"verify": {"hmac_sha256": {"header": "X-Hub-Signature-256", "secret_env": "SIG", "prefix": "sha256="}}}
    check("hmac with prefix ok (sha256=<hex>)", ingest.verify_request(mp, body, {"X-Hub-Signature-256": "sha256=" + good}, {"SIG": secret})[0])
    check("hmac with prefix: bare hex rejected", not ingest.verify_request(mp, body, {"X-Hub-Signature-256": good}, {"SIG": secret})[0])
    check("hmac with prefix: wrong secret rejected", not ingest.verify_request(mp, body, {"X-Hub-Signature-256": "sha256=" + good}, {"SIG": "other"})[0])
    # generic match / value features used by event mappings (e.g. github.webhook)
    run = {"branch": "main", "repo": {"default": "main"}, "event": "push", "empty": ""}
    check("same: equal fields match", ingest.condition_matches({"same": [["$.branch", "$.repo.default"]]}, run))
    check("same: different fields do not match", not ingest.condition_matches({"same": [["$.branch", "$.event"]]}, run))
    check("same: empty fields never match", not ingest.condition_matches({"same": [["$.empty", "$.missing"]]}, run))
    check("jsonpath_not: excluded value does not match", not ingest.condition_matches({"jsonpath_not": {"$.event": ["push"]}}, run))
    check("jsonpath_not: other value matches", ingest.condition_matches({"jsonpath_not": {"$.event": ["pull_request"]}}, run))
    L = {"A": {"o/r": "api"}, "T": {"api": "critical"}}
    spec = {"value": "o/r", "lookup": ["A", "T"], "map": {"critical": "P0", "standard": "P1"}, "map_default": "P2"}
    check("chained lookup then map", ingest.resolve_value(spec, {}, L) == "P0")
    check("chained lookup miss -> map_default", ingest.resolve_value({**spec, "value": "x/y"}, {}, L) == "P2")
    check("lookup_miss template", ingest.resolve_value({"jsonpath": "$.r", "lookup": "A", "lookup_miss": "unknown {{ $.r }}"}, {"r": "x/y"}, L) == "unknown x/y")
    check("map_default for unmapped value", ingest.resolve_value({"value": "zzz", "map": {"a": "b"}, "map_default": "d"}, {}) == "d")
    check("timestamped hmac too old", not ingest.verify_request(m2, body, {"X-TS": f"t={int(ts) - 3600},v1={sig}"}, {"SIG": secret})[0])


def section_mapping_conformance() -> None:
    print("\n[2] Event source conformance (every built-in mapping)")
    maps = load_mappings()
    check("built-in mappings found", len(maps) >= 3, str(len(maps)))
    for m in maps:
        name = f"{m.get('provider')}.{m.get('kind')}"
        check(f"{name}: validates", ingest.validate_mapping(m) == [], str(ingest.validate_mapping(m)))
        examples = m.get("examples") or []
        statuses = {(e.get("expect") or {}).get("status") for e in examples}
        check(f"{name}: has a firing example", "firing" in statuses)
        if (m.get("resolve") or {}).get("when"):
            check(f"{name}: has a resolved example", "resolved" in statuses)
        for ex in examples:
            doc = ex.get("body") if m["kind"] == "webhook" else ex.get("email")
            hit = ingest.match_mapping([m], m["kind"], str(m.get("name") or ""), doc, ex.get("headers") or {})
            exp = ex.get("expect") or {}
            if exp.get("matched") is False:
                check(f"{name}: {ex['name']}: not matched", hit is None)
                continue
            if not hit:
                check(f"{name}: {ex['name']}: matched", False, "no match")
                continue
            now = 1_800_000_000.0
            alert = ingest.build_alert(m, doc, ex.get("lookups") or {}, now=now)
            labels = alert["labels"]
            model_ok = labels.get("alertname") and labels.get("severity") in ingest.SEVERITIES and labels.get("provider") and alert["annotations"].get("title")
            check(f"{name}: {ex['name']}: unified event model", bool(model_ok), json.dumps(alert))
            want = exp.get("labels") or {}
            check(f"{name}: {ex['name']}: labels", all(labels.get(k) == str(v) for k, v in want.items()), f"{labels} vs {want}")
            resolved = alert["endsAt"] == ingest._iso(now)
            check(f"{name}: {ex['name']}: status {exp.get('status')}", resolved == (exp.get("status") == "resolved"), alert["endsAt"])


def post(url: str, body, headers: dict | None = None, raw: bytes | None = None) -> tuple[int, dict]:
    data = raw if raw is not None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.getcode(), json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def get(url: str, headers: dict | None = None) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=10) as r:
            return r.getcode(), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def sign(secret: str, raw: bytes, prefix: str = "") -> str:
    return prefix + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def section_relay() -> None:
    print("\n[3] alert-relay hub endpoints")
    calls: list[str] = []

    def answer(path: str):
        calls.append(path)
        if path.startswith("/bot"):
            return 200, '{"ok": true, "result": {}}'
        if path.startswith("/discord"):
            return 204, ""
        return 200, '{"code": 0}'

    rec = Recorder(answer)
    td = tempfile.mkdtemp(prefix="keel-hub-")
    state = os.path.join(td, "state.json")
    maps = load_mappings()
    cfg = relay_app.load_config()
    cfg.update({
        "stack_name": "acme",
        "retry_delay_seconds": 0,
        "state_file": state,
        "timezone": "Asia/Shanghai",
        "notify": {
            "P0": [
                {"channel": "feishu", "webhook_env": "T_FEISHU_P0", "mention": ["ou_oncall"]},
                {"channel": "telegram", "bot_token_env": "T_TG_TOKEN", "chat_id_env": "T_TG_CHAT"},
            ],
            "P1": [{"channel": "discord", "webhook_env": "T_DISCORD"}],
            "P2": [{"channel": "slack", "webhook_env": "T_SLACK", "mention": ["U123"]}],
        },
        "digest": {"mode": "relay", "at": "09:00", "timezone": "Asia/Shanghai"},
        "ingest": {"alertmanager_url": rec.url, "mappings": maps, "lookups": {"resources.by_id": {"abcdefghijklmnopqrst": "supabase-main"}}},
        "heartbeats": {"nightly-export": {"project": "nichepop"}},
    })
    os.environ.update({
        "T_FEISHU_P0": f"{rec.url}/feishu", "T_TG_TOKEN": "tok", "T_TG_CHAT": "-100", "TELEGRAM_API_URL": rec.url,
        "T_DISCORD": f"{rec.url}/discord", "T_SLACK": f"{rec.url}/slack",
        "ALERT_RELAY_INGEST_TOKEN": "in-tok", "ALERT_RELAY_ADMIN_TOKEN": "ad-tok",
        "DEADMAN_HEARTBEAT_URL": f"{rec.url}/deadman", "SENTRY_CLIENT_SECRET": "cs",
    })
    relay_app.DIGEST.__init__()
    relay_app.DIGEST.load(state)
    holder = relay_app.ConfigHolder(cfg)
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), relay_app.make_handler(holder))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    auth = {"Authorization": "Bearer in-tok"}
    admin = {"Authorization": "Bearer ad-tok"}
    sentry_body = next(e for e in maps if e["provider"] == "sentry")["examples"][0]["body"]
    sentry_raw = json.dumps(sentry_body).encode()
    s_hdr = {"Sentry-Hook-Resource": "issue"}
    try:
        # ingest authentication: a mapping with `verify` accepts only its signature
        code, _ = post(f"{base}/ingest/sentry", None, s_hdr, raw=sentry_raw)
        check("signed mapping: no signature -> 401", code == 401, str(code))
        code, _ = post(f"{base}/ingest/sentry", None, {**auth, **s_hdr}, raw=sentry_raw)
        check("signed mapping: the ingest token alone is not enough -> 401", code == 401, str(code))
        code, _ = post(f"{base}/ingest/sentry?token=in-tok", None, s_hdr, raw=sentry_raw)
        check("signed mapping: ?token= is not accepted -> 401", code == 401, str(code))
        code, out = post(f"{base}/ingest/sentry", None, {**s_hdr, "Sentry-Hook-Signature": "bad"}, raw=sentry_raw)
        check("bad Sentry signature rejected", code == 401, str(out))
        code, out = post(f"{base}/ingest/sentry", None, {**s_hdr, "Sentry-Hook-Signature": sign("cs", sentry_raw)}, raw=sentry_raw)
        am = rec.paths("/api/v2/alerts")
        check("good Sentry signature accepted without any token", code == 200 and out.get("accepted"), str(out))
        check("alert POSTed to Alertmanager /api/v2/alerts", len(am) == 1 and am[0]["body"][0]["labels"]["alertname"] == "SentryIssue", str(am[-1:]))
        # empty secret: fail closed
        os.environ["SENTRY_CLIENT_SECRET"] = ""
        code, out = post(f"{base}/ingest/sentry", None, {**auth, **s_hdr, "Sentry-Hook-Signature": sign("", sentry_raw)}, raw=sentry_raw)
        check("empty signature secret -> 503, event rejected, nothing sent to Alertmanager", code == 503 and "SENTRY_CLIENT_SECRET" in out.get("error", "")
              and len(rec.paths("/api/v2/alerts")) == 1, str(out))
        check("startup check lists the mapping whose secret is empty", any("SENTRY_CLIENT_SECRET is empty" in x for x in relay_app.unsigned_mappings(cfg)))
        os.environ["SENTRY_CLIENT_SECRET"] = "cs"
        # github workflow_run webhook: X-Hub-Signature-256, default branch failure -> P1, success -> resolved
        cfg["ingest"]["lookups"].update({"projects.by_alias": {"acme/shopkit": "shopkit"}, "projects.tier": {"shopkit": "standard"}})
        gh_map = next(e for e in maps if e["provider"] == "github")
        fail = next(e for e in gh_map["examples"] if e["expect"].get("status") == "firing")["body"]
        fail = {**fail, "repository": {"full_name": "acme/shopkit", "default_branch": "main"}}
        ok = {**fail, "workflow_run": {**fail["workflow_run"], "conclusion": "success"}}
        os.environ["GITHUB_WEBHOOK_SECRET"] = "gh-secret"
        gh_hdr = {"X-GitHub-Event": "workflow_run"}
        raw = json.dumps(fail).encode()
        code, out = post(f"{base}/ingest/github", None, {**gh_hdr, "X-Hub-Signature-256": "sha256=" + "0" * 64}, raw=raw)
        check("github: bad X-Hub-Signature-256 rejected", code == 401, str(out))
        code, out = post(f"{base}/ingest/github", None, gh_hdr, raw=raw)
        check("github: missing signature rejected", code == 401, str(out))
        n = len(rec.paths("/api/v2/alerts"))
        code, out = post(f"{base}/ingest/github", None, {**gh_hdr, "X-Hub-Signature-256": sign("gh-secret", raw, "sha256=")}, raw=raw)
        am = rec.paths("/api/v2/alerts")
        lab = am[-1]["body"][0]["labels"] if len(am) > n else {}
        check("github: signed default-branch failure -> P1 CIWorkflowFailed on shopkit", code == 200 and lab.get("alertname") == "CIWorkflowFailed"
              and lab.get("severity") == "P1" and lab.get("project") == "shopkit", str(out))
        raw = json.dumps(ok).encode()
        code, out = post(f"{base}/ingest/github", None, {**gh_hdr, "X-Hub-Signature-256": sign("gh-secret", raw, "sha256=")}, raw=raw)
        am = rec.paths("/api/v2/alerts")
        check("github: later success resolves the same alert (endsAt, same labels)", code == 200 and bool(am[-1]["body"][0].get("endsAt"))
              and am[-1]["body"][0]["labels"] == lab, str(am[-1:]))
        pr = {**fail, "workflow_run": {**fail["workflow_run"], "event": "pull_request"}}
        raw = json.dumps(pr).encode()
        code, out = post(f"{base}/ingest/github", None, {**gh_hdr, "X-Hub-Signature-256": sign("gh-secret", raw, "sha256=")}, raw=raw)
        check("github: signed pull request run ignored (202)", code == 202 and not out.get("accepted"), str(out))
        raw = b'{"zen": "hi"}'
        code, out = post(f"{base}/ingest/github", None, {"X-GitHub-Event": "ping", "X-Hub-Signature-256": sign("gh-secret", raw, "sha256=")}, raw=raw)
        check("github: signed ping ignored (202)", code == 202, str(out))
        code, out = post(f"{base}/ingest/github", None, {"X-GitHub-Event": "ping"}, raw=raw)
        check("github: unsigned ping -> 401 (nothing reveals what is configured)", code == 401, str(out))
        del os.environ["GITHUB_WEBHOOK_SECRET"]
        code, out = post(f"{base}/ingest/sentry", {"action": "assigned"}, {**auth, **s_hdr})
        check("unmatched event with the ingest token ignored (202)", code == 202 and not out.get("accepted"), str(out))
        code, out = post(f"{base}/ingest/nope", {"a": 1})
        check("unknown /ingest/<name> without auth -> 401", code == 401, str(out))
        # email: a mapping without verify needs the bearer token (header only)
        email = {"from": "Supabase <noreply@supabase.com>", "subject": "Project abcdefghijklmnopqrst is running out of disk space", "text": "85%", "received_at": "2026-12-24T08:00:00Z"}
        code, _ = post(f"{base}/ingest/email", email)
        check("unsigned mapping: no token -> 401", code == 401)
        code, _ = post(f"{base}/ingest/email?token=in-tok", email)
        check("unsigned mapping: ?token= refused unless the mapping sets accept_query_token", code == 401)
        code, _ = post(f"{base}/ingest/email", email, {"Authorization": "Bearer ad-tok"})
        check("unsigned mapping: the admin token is not an ingest token", code == 401)
        code, out = post(f"{base}/ingest/email", email, auth)
        check("email ingest -> SupabaseDiskUsageHigh on supabase-main", code == 200 and out["alert"]["labels"].get("resource") == "supabase-main"
              and out["alert"]["labels"]["alertname"] == "SupabaseDiskUsageHigh", str(out))
        qmap = {"provider": "legacy-cron", "kind": "webhook", "name": "legacy-cron", "accept_query_token": True, "alert": {"alertname": "CronFailed", "severity": "P1"}}
        cfg["ingest"]["mappings"].append(qmap)
        code, _ = post(f"{base}/ingest/legacy-cron?token=in-tok", {"job": "x"})
        code2, _ = post(f"{base}/ingest/legacy-cron?token=wrong", {"job": "x"})
        check("accept_query_token: ?token=<ingest token> accepted, wrong token 401", code == 200 and code2 == 401, f"{code} {code2}")
        cfg["ingest"]["mappings"].remove(qmap)
        # Alertmanager down -> 502 (so the sender retries)
        cfg["ingest"]["alertmanager_url"] = "http://127.0.0.1:9"
        code, _ = post(f"{base}/ingest/email", email, auth)
        check("Alertmanager unreachable -> 502", code == 502, str(code))
        cfg["ingest"]["alertmanager_url"] = rec.url

        # Alertmanager webhook: P0 fans out to feishu + telegram with mention
        am_payload = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "SupabaseDiskUsageHigh", "severity": "P0", "resource": "supabase-main", "provider": "supabase"},
                                                      "annotations": {"summary": "disk 97% used"}, "startsAt": "2026-12-24T08:00:00Z", "fingerprint": "fp0"}]}
        before = len(rec.requests)
        code, out = post(f"{base}/webhook/alertmanager", am_payload, auth)
        new = rec.requests[before:]
        feishu = [r for r in new if r["path"] == "/feishu"]
        tg = [r for r in new if r["path"].startswith("/bottok/sendMessage")]
        check("P0 delivered to every webhook of notify.P0", code == 200 and len(feishu) == 1 and len(tg) == 1, str([r["path"] for r in new]))
        check("P0 card mentions on-call (feishu <at>)", feishu and "<at id=ou_oncall></at>" in json.dumps(feishu[0]["body"], ensure_ascii=False))
        check("card shows resource/provider", feishu and "supabase-main" in json.dumps(feishu[0]["body"], ensure_ascii=False))
        check("telegram gets chat_id from env", tg and tg[0]["body"].get("chat_id") == "-100")
        resolved = {**am_payload, "status": "resolved", "alerts": [{**am_payload["alerts"][0], "status": "resolved"}]}
        before = len(rec.requests)
        post(f"{base}/webhook/alertmanager", resolved, auth)
        new = [r for r in rec.requests[before:] if r["path"] == "/feishu"]
        check("resolved card is green and has no mention", new and new[0]["body"]["card"]["header"]["template"] == "green" and "<at" not in json.dumps(new[0]["body"]))
        # P1 -> discord
        p1 = {"alerts": [{"status": "firing", "labels": {"alertname": "SentryIssue", "severity": "P1", "project": "nichepop"}, "annotations": {"title": "ZeroDivisionError", "url": "https://acme.sentry.io/issues/1/"}}]}
        before = len(rec.requests)
        post(f"{base}/webhook/alertmanager", p1, auth)
        d = [r for r in rec.requests[before:] if r["path"] == "/discord"]
        check("P1 -> discord embed with title annotation and link", d and "ZeroDivisionError" in json.dumps(d[0]["body"]) and "acme.sentry.io" in json.dumps(d[0]["body"]))

        # card injection: external text can neither mention everyone nor add links / buttons
        evil = {"alerts": [{"status": "firing", "labels": {"alertname": "Inject", "severity": "P0", "project": "x<at id=all></at>"},
                            "annotations": {"summary": "hi <at id=all></at> [click](https://evil.example)", "description": "**owned** <font color=red>x</font>",
                                            "url": "javascript:alert(1)", "runbook_url": "http://plain-http.example/runbook"}}]}
        before = len(rec.requests)
        post(f"{base}/webhook/alertmanager", evil, auth)
        fe = [r for r in rec.requests[before:] if r["path"] == "/feishu"]
        body = fe[0]["body"]["card"] if fe else {}
        content = body.get("elements", [{}])[0].get("content", "")
        check("feishu: injected <at id=all> and Markdown link are escaped", fe and "<at id=all>" not in content and "](https://evil.example)" not in content
              and "&#60;at id=all&#62;" in content and "<font" not in content, content)
        check("feishu: the configured mention is still there", "<at id=ou_oncall></at>" in content, content)
        check("buttons only for https URLs (javascript: and http: dropped)", not [e for e in body.get("elements", []) if e.get("tag") == "action"], json.dumps(body)[:400])

        # P2 -> buffered, not sent
        p2 = {"alerts": [{"status": "firing", "labels": {"alertname": "CertificateExpiring", "severity": "P2", "project": "shopkit"}, "annotations": {"summary": "TLS expires in 10 days"},
                          "fingerprint": "fp2", "startsAt": "2026-12-24T01:00:00Z"},
                         {"status": "firing", "labels": {"alertname": "ProbeSlow", "severity": "P2", "project": "ledger"}, "annotations": {"summary": "slow"}, "fingerprint": "fp3"}]}
        before = len(rec.requests)
        code, out = post(f"{base}/webhook/alertmanager", p2, auth)
        check("P2 buffered (nothing sent)", code == 200 and not [r for r in rec.requests[before:] if r["path"] == "/slack"], str(out))
        check("buffer persisted to state file", len(json.load(open(state))["digest_firing"]) == 2)
        post(f"{base}/webhook/alertmanager", {"alerts": [{**p2["alerts"][1], "status": "resolved"}]}, auth)
        code, body = get(f"{base}/digest", admin)
        check("GET /digest (admin) shows 1 firing, 1 resolved", code == 200 and json.loads(body)["resolved_since_last"] == 1 and len(json.loads(body)["firing"]) == 1, body)
        relay_app.DIGEST.__init__()
        relay_app.DIGEST.load(state)
        check("restart keeps the digest buffer", len(relay_app.DIGEST.firing) == 1 and len(relay_app.DIGEST.resolved) == 1)
        before = len(rec.requests)
        code, out = post(f"{base}/digest/flush", {}, admin)
        sl = [r for r in rec.requests[before:] if r["path"] == "/slack"]
        txt = json.dumps(sl[0]["body"], ensure_ascii=False) if sl else ""
        check("POST /digest/flush sends one digest card to notify.P2", code == 200 and len(sl) == 1 and "P2 汇总" in txt, str(out))
        check("digest lists the firing alert and the resolved count", "TLS expires" in txt and "ProbeSlow" in txt)
        check("digest times are in hub.timezone (01:00Z -> 09:00 Asia/Shanghai), not UTC", "12-24 09:00 (Asia/Shanghai)" in txt and "UTC" not in txt, txt[:600])
        check("digest card mentions nobody (P2 never pages)", "<@U123>" not in txt and "U123" not in txt, txt[:600])
        code, out = post(f"{base}/digest/flush", {}, admin)
        check("second flush keeps still-firing items, clears resolved", out.get("firing") == 1 and out.get("resolved") == 0, str(out))
        import datetime
        from zoneinfo import ZoneInfo
        relay_app.DIGEST.last_digest_day = ""
        at9 = datetime.datetime(2026, 12, 24, 9, 0, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        at8 = datetime.datetime(2026, 12, 24, 8, 59, tzinfo=ZoneInfo("Asia/Shanghai"))
        check("digest due at 09:00 Asia/Shanghai, not before", relay_app.digest_due(cfg, at9) and not relay_app.digest_due(cfg, at8))
        relay_app.DIGEST.last_digest_day = "2026-12-24"
        check("digest not due twice a day", not relay_app.digest_due(cfg, at9))

        # heartbeats: header only
        code, _ = get(f"{base}/heartbeat/nightly-export", auth)
        check("declared heartbeat accepted (Authorization header)", code == 200)
        code, _ = get(f"{base}/heartbeat/nightly-export?token=in-tok")
        check("heartbeat with ?token= -> 401", code == 401)
        code, _ = get(f"{base}/heartbeat/unknown", auth)
        check("undeclared heartbeat 404", code == 404)
        code, metrics = get(f"{base}/metrics")
        check("/metrics without the admin token -> 401", code == 401)
        code, metrics = get(f"{base}/metrics", admin)
        check("heartbeat exported as keel_heartbeat_last_seen_timestamp_seconds", 'keel_heartbeat_last_seen_timestamp_seconds{heartbeat="nightly-export",project="nichepop"}' in metrics)
        check("ingest counters exported", 'keel_hub_ingest_total{mapping="sentry.webhook",result="accepted"}' in metrics and 'result="rejected"' in metrics)
        check("per-channel counters exported", 'keel_alert_relay_channel_deliveries_total{severity="P0",channel="telegram",status="delivered"}' in metrics)

        # dead-man's switch: pinged only when the Watchdog arrives
        relay_app._LAST_WATCHDOG_PING[0] = 0.0
        check("no dead-man ping before any Watchdog", not rec.paths("/deadman"))
        code, out = post(f"{base}/webhook/watchdog", {"alerts": [{"labels": {"alertname": "Watchdog"}}]}, auth)
        check("Watchdog arrival pings the dead-man switch", code == 200 and out.get("pinged") and len(rec.paths("/deadman")) == 1, str(out))
        code, out = post(f"{base}/webhook/watchdog", {"alerts": [{"labels": {"alertname": "Watchdog"}}]}, auth)
        check("... at most once a minute", not out.get("pinged") and len(rec.paths("/deadman")) == 1, str(out))
        check("the relay has no background dead-man thread", not hasattr(relay_app, "start_deadman_thread") and "deadman" not in [t.name for t in threading.enumerate()])
        code, out = post(f"{base}/webhook/sentry", {"project_slug": "web"}, auth)
        check("removed /webhook/sentry -> 404", code == 404, str(code))
        code, _ = get(f"{base}/verify/sentry/abc", admin)
        check("removed /verify/sentry -> 404", code == 404, str(code))
    finally:
        srv.shutdown()
        for k in ("DEADMAN_HEARTBEAT_URL", "TELEGRAM_API_URL", "SENTRY_CLIENT_SECRET"):
            os.environ.pop(k, None)


def section_reload() -> None:
    print("\n[4] atomic reload under load, workers follow the config")
    td = pathlib.Path(tempfile.mkdtemp(prefix="keel-reload-"))
    rec = Recorder()
    cfg_file = td / "config.json"
    base_cfg = {"stack_name": "r", "retry_delay_seconds": 0, "notify": {"P0": [{"channel": "feishu", "webhook_env": "T_R"}], "P1": [{"channel": "feishu", "webhook_env": "T_R"}], "P2": []},
                "ingest": {"alertmanager_url": rec.url, "mappings": [{"provider": "x", "kind": "webhook", "name": "x", "alert": {"alertname": "X", "severity": "P1"}}], "lookups": {}}}
    cfg_file.write_text(json.dumps(base_cfg))
    os.environ.update({"ALERT_RELAY_CONFIG": str(cfg_file), "T_R": f"{rec.url}/r"})
    holder = relay_app.ConfigHolder(relay_app.load_config())
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), relay_app.make_handler(holder))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    auth = {"Authorization": "Bearer in-tok"}
    admin = {"Authorization": "Bearer ad-tok"}
    # readers inside the process see either the old or the new config, never an empty one
    stop = threading.Event()
    seen_bad = [0]
    reads = [0]

    def reader():
        while not stop.is_set():
            c = holder.get()
            reads[0] += 1
            if not (c.get("ingest") or {}).get("mappings") or not c.get("notify"):
                seen_bad[0] += 1

    import sys as _sys
    old_interval = _sys.getswitchinterval()
    _sys.setswitchinterval(1e-5)
    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    for _ in range(200):
        relay_app.reload_config(holder)
    stop.set()
    for t in threads:
        t.join()
    _sys.setswitchinterval(old_interval)
    check(f"200 reloads with 4 concurrent readers: no empty config seen ({reads[0]} reads)", seen_bad[0] == 0 and reads[0] > 0, str(seen_bad[0]))
    # and over HTTP: events keep being accepted while reloads run
    results: list[int] = []
    stop.clear()

    def sender():
        while not stop.is_set():
            results.append(post(f"{base}/ingest/x", {"a": 1}, auth)[0])

    def reloader():
        while not stop.is_set():
            post(f"{base}/-/reload", {}, admin)

    ts = [threading.Thread(target=sender) for _ in range(4)] + [threading.Thread(target=reloader) for _ in range(2)]
    for t in ts:
        t.start()
    time.sleep(3)
    stop.set()
    for t in ts:
        t.join()
    check(f"ingest during concurrent reloads: every event accepted ({len(results)} requests)", results and all(c == 200 for c in results), str(sorted(set(results))))
    # workers follow the config: digest off -> on -> off
    out = relay_app.reload_config(holder)
    check("digest off: no digest worker", "p2-digest" not in out["workers"], str(out))
    cfg_file.write_text(json.dumps({**base_cfg, "digest": {"mode": "relay", "at": "23:59"}}))
    code, out = post(f"{base}/-/reload", {}, admin)
    time.sleep(0.2)
    names = [t.name for t in threading.enumerate()]
    check("reload with digest on starts the digest worker", code == 200 and out["workers"] == ["p2-digest"] and "p2-digest" in names, f"{out} {names}")
    cfg_file.write_text(json.dumps(base_cfg))
    code, out = post(f"{base}/-/reload", {}, admin)
    time.sleep(0.3)
    names = [t.name for t in threading.enumerate()]
    check("reload with digest off stops it", out["workers"] == [] and "p2-digest" not in names, f"{out} {names}")
    relay_app.WORKERS.stop()
    srv.shutdown()
    for k in ("ALERT_RELAY_CONFIG", "T_R", "ALERT_RELAY_INGEST_TOKEN", "ALERT_RELAY_ADMIN_TOKEN"):
        os.environ.pop(k, None)


def main() -> int:
    section_engine()
    section_mapping_conformance()
    section_relay()
    section_reload()
    print(f"\nRelay hub summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
