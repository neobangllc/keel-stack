#!/usr/bin/env python3
"""Core checks after v0.7.0 (no self-hosted stack): stack.yml schema and removed keys, removed
commands, `check`, `notify-test` against a live mock webhook, and alert-relay's base endpoints
(Alertmanager / Grafana webhooks, metrics, body limits, PagerDuty, token, config reload)."""
from __future__ import annotations

import base64
import glob
import hashlib
import hmac
import http.client
import http.server
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "services" / "alert-relay"))

from keel_stack.config import REMOVED_KEYS, resolve_config, validate_against_schema  # noqa: E402
import app as relay_app  # noqa: E402

CLI = str(REPO_ROOT / "bin" / "keel-stack")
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


def run_cli(args: list[str], cwd: pathlib.Path, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **(env_extra or {})}
    return subprocess.run([CLI, *args], cwd=cwd, capture_output=True, text=True, env=env)


def section_schema() -> None:
    print("\n[1] stack.yml schema and removed keys")
    for p in sorted(glob.glob(str(REPO_ROOT / "examples" / "**" / "*stack.yml"), recursive=True)):
        raw = yaml.safe_load(open(p, encoding="utf-8"))
        errs = validate_against_schema(raw)
        check(f"{pathlib.Path(p).relative_to(REPO_ROOT)} passes the schema", errs == [], str(errs))
    for key in REMOVED_KEYS:
        errs = validate_against_schema({"version": 1, key: {}})
        check(f"removed key `{key}` is rejected with the migration hint", any("v0.7.0" in e and "CHANGELOG" in e for e in errs), str(errs))
    eff = resolve_config({"version": 1, "name": "x"})
    check("resolve_config keeps the legacy notify routes", eff["notify"]["routes"]["p0_prod"] == "ALERT_WEBHOOK_P0_PROD")


def section_cli() -> None:
    print("\n[2] removed commands, check")
    with tempfile.TemporaryDirectory() as td:
        tdir = pathlib.Path(td)
        for cmd in ("init", "sync", "up", "down", "status"):
            p = run_cli([cmd], tdir)
            check(f"`keel-stack {cmd}` exits 2 with a migration hint", p.returncode == 2 and "v0.7.0" in p.stderr and "keel-stack build" in p.stderr, p.stderr[-300:])
        (tdir / "stack.yml").write_text("version: 1\nname: t\npresets: [minimal]\n")
        p = run_cli(["check"], tdir)
        check("check rejects an old self-hosted stack.yml with the hint", p.returncode == 1 and "removed in keel-stack v0.7.0" in p.stderr, p.stderr)
        (tdir / "stack.yml").write_text("version: 1\nname: t\nproviders: { notify: feishu }\n")
        p = run_cli(["check"], tdir)
        check("check accepts a valid stack.yml", p.returncode == 0 and "OK" in p.stdout, p.stderr)
        p = run_cli(["check", "--config", str(REPO_ROOT / "examples" / "notification-hub" / "stack.yml")], tdir)
        check("check validates the hub block too", p.returncode == 0, p.stderr)


class Mock:
    def __init__(self) -> None:
        self.primary: list[dict[str, Any]] = []
        self.fallback: list[dict[str, Any]] = []
        self.pagerduty: list[dict[str, Any]] = []
        self.mode = {"primary": "ok", "fail_first_n": 0, "n": 0}
        m = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
                if self.path == "/primary":
                    m.mode["n"] += 1
                    m.primary.append(body)
                    mode = m.mode["primary"]
                    if mode == "ok" or (mode == "flaky" and m.mode["n"] > m.mode["fail_first_n"]):
                        return self._send(200, {"code": 0, "msg": "success"})
                    return self._send(200, {"code": 11232 if mode == "flaky" else 19021, "msg": "fail"})
                if self.path in ("/pagerduty", "/pagerduty-reject"):
                    m.pagerduty.append(body)
                    return self._send(202, {"status": "success" if self.path == "/pagerduty" else "invalid event", "dedup_key": "k"})
                if self.path == "/fallback":
                    m.fallback.append(body)
                    return self._send(200, {"StatusCode": 0})
                self._send(404, {})

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


def section_notify_test(mock: Mock) -> None:
    print("\n[3] notify-test against a live mock webhook")
    secret = "test-feishu-hmac-secret"
    with tempfile.TemporaryDirectory() as td:
        tdir = pathlib.Path(td)
        (tdir / "stack.yml").write_text("version: 1\nname: t\n")
        mock.mode.update(primary="ok", n=0)
        p = run_cli(["notify-test", "--route", "p0_prod", "--retry-delay", "0.01"], tdir, {"ALERT_WEBHOOK_P0_PROD": f"{mock.url}/primary", "FEISHU_SIGN_SECRET": secret})
        check("notify-test Feishu code==0 succeeds", p.returncode == 0 and len(mock.primary) == 1, p.stderr)
        sent = mock.primary[-1]
        ts = sent.get("timestamp", "")
        want = base64.b64encode(hmac.new(f"{ts}\n{secret}".encode(), b"", digestmod=hashlib.sha256).digest()).decode()
        check("notify-test HMAC-SHA256 signature matches the Feishu spec", sent.get("sign") == want and bool(ts))
        mock.mode.update(primary="flaky", fail_first_n=1, n=0)
        p = run_cli(["notify-test", "--route", "p0_prod", "--retry-delay", "0.01"], tdir, {"ALERT_WEBHOOK_P0_PROD": f"{mock.url}/primary"})
        check("HTTP 200 with code!=0 is retried until it succeeds", p.returncode == 0 and mock.mode["n"] == 2, p.stderr)
        mock.mode.update(primary="fail", n=0)
        mock.fallback.clear()
        p = run_cli(["notify-test", "--route", "p0_prod", "--retry-delay", "0.01"], tdir,
                    {"ALERT_WEBHOOK_P0_PROD": f"{mock.url}/primary", "ALERT_WEBHOOK_FALLBACK": f"{mock.url}/fallback"})
        check("persistent failure fails over to ALERT_WEBHOOK_FALLBACK after 3 tries", p.returncode == 0 and mock.mode["n"] == 3 and len(mock.fallback) == 1, p.stderr)
        check("fallback card carries [FALLBACK]", mock.fallback and mock.fallback[0]["card"]["header"]["title"]["content"].startswith("[FALLBACK]"))
        p = run_cli(["notify-test", "--dry-run"], tdir)
        check("notify-test --dry-run sends nothing", p.returncode == 0 and json.loads(p.stdout)["dry_run"] is True)


def section_relay(mock: Mock) -> None:
    print("\n[4] alert-relay base endpoints")
    td = pathlib.Path(tempfile.mkdtemp())
    cfg_file = td / "config.json"
    cfg_file.write_text(json.dumps({"stack_name": "core", "retry_delay_seconds": 0.01, "service_runbooks": {"billing-api": "https://docs.acme.io/runbooks/billing"}}))
    os.environ.update({"ALERT_RELAY_CONFIG": str(cfg_file), "ALERT_WEBHOOK_P0_PROD": f"{mock.url}/primary", "ALERT_WEBHOOK_P1_OPS": f"{mock.url}/primary"})
    cfg = relay_app.load_config()
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), relay_app.make_handler(cfg))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(path: str, payload: Any, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(base + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    try:
        hz = json.loads(urllib.request.urlopen(base + "/healthz", timeout=5).read())
        check("GET /healthz ok and reports the config sha256", hz.get("status") == "ok" and hz.get("config_sha256") == hashlib.sha256(cfg_file.read_bytes()).hexdigest(), str(hz))
        mock.mode.update(primary="ok", n=0)
        mock.primary.clear()
        am = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "HighErrorRate", "severity": "critical", "service": "billing-api"},
                                              "annotations": {"summary": "5xx on billing-api"}, "startsAt": "2026-12-22T07:00:00Z"}]}
        code, res = post("/webhook/alertmanager", am)
        card = mock.primary[-1]["card"] if mock.primary else {}
        check("/webhook/alertmanager -> red Feishu card with the service runbook", code == 200 and card.get("header", {}).get("template") == "red"
              and "https://docs.acme.io/runbooks/billing" in json.dumps(card), json.dumps(res))
        code, res = post("/webhook/grafana", {"status": "resolved", "alerts": [{"status": "resolved", "labels": {"alertname": "HighLatency", "severity": "P1", "service": "billing-api"},
                                                                                 "annotations": {"summary": "ok"}}]})
        check("/webhook/grafana resolved -> green card", code == 200 and mock.primary[-1]["card"]["header"]["template"] == "green")
        m_txt = urllib.request.urlopen(base + "/metrics", timeout=5).read().decode()
        check("GET /metrics exposes delivery counters", "keel_alert_relay_up 1" in m_txt and "keel_alert_relay_deliveries_total" in m_txt)

        def raw_post(length: str, body: bytes = b"") -> int:
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            try:
                conn.putrequest("POST", "/webhook/alertmanager")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", length)
                conn.endheaders(body)
                return conn.getresponse().status
            finally:
                conn.close()

        check("non-numeric Content-Length -> 400", raw_post("abc") == 400)
        check("oversized body -> 413", raw_post(str(relay_app.MAX_BODY_BYTES + 1)) == 413)
        check("invalid JSON -> 400", raw_post("5", b"{oops") == 400)
        # config reload in place
        cfg_file.write_text(json.dumps({"stack_name": "core-reloaded", "retry_delay_seconds": 0.01}))
        code, res = post("/-/reload", {})
        hz = json.loads(urllib.request.urlopen(base + "/healthz", timeout=5).read())
        check("POST /-/reload re-reads the config file", code == 200 and hz.get("stack") == "core-reloaded" and res.get("config_sha256") == hashlib.sha256(cfg_file.read_bytes()).hexdigest())
    finally:
        srv.shutdown()
    import keel_stack.notify as shared

    check("relay delivers through the shared keel_stack.notify", relay_app.notify is shared and not hasattr(relay_app, "build_payload"))
    # PagerDuty + token
    os.environ["ALERT_RELAY_WEBHOOK_TOKEN"] = "s3cret"
    os.environ["PAGERDUTY_ROUTING_KEY"] = "rk-123"
    pd_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), relay_app.make_handler(dict(cfg, provider="pagerduty")))
    os.environ.pop("ALERT_RELAY_WEBHOOK_TOKEN")
    threading.Thread(target=pd_srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{pd_srv.server_address[1]}"
    alert = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "E", "severity": "P0", "service": "billing-api"}, "annotations": {"summary": "5xx"}}]}
    try:
        os.environ["ALERT_WEBHOOK_P0_PROD"] = f"{mock.url}/pagerduty"
        c1, _ = post("/webhook/alertmanager", alert)
        c2, _ = post("/webhook/alertmanager", alert, {"Authorization": "Bearer wrong"})
        check("webhook token: missing / wrong -> 401", c1 == 401 and c2 == 401)
        c3, r3 = post("/webhook/alertmanager", alert, {"Authorization": "Bearer s3cret"})
        body = mock.pagerduty[-1] if mock.pagerduty else {}
        check("PagerDuty trigger with routing key", c3 == 200 and body.get("event_action") == "trigger" and body.get("routing_key") == "rk-123", json.dumps(r3))
        post("/webhook/alertmanager", {"status": "resolved", "alerts": [dict(alert["alerts"][0], status="resolved")]}, {"Authorization": "Bearer s3cret"})
        check("PagerDuty resolve with the same dedup_key", mock.pagerduty[-1].get("event_action") == "resolve" and mock.pagerduty[-1].get("dedup_key") == body.get("dedup_key"))
        os.environ["ALERT_WEBHOOK_P0_PROD"] = f"{mock.url}/pagerduty-reject"
        c4, r4 = post("/webhook/alertmanager", alert, {"Authorization": "Bearer s3cret"})
        check("PagerDuty non-success receipt -> 502", c4 == 502 and r4["results"][0]["delivered"] is False)
    finally:
        pd_srv.shutdown()
        for k in ("ALERT_WEBHOOK_P0_PROD", "ALERT_WEBHOOK_P1_OPS", "PAGERDUTY_ROUTING_KEY", "ALERT_RELAY_CONFIG"):
            os.environ.pop(k, None)


def main() -> int:
    section_schema()
    section_cli()
    mock = Mock()
    section_notify_test(mock)
    section_relay(mock)
    print(f"\nCore summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
