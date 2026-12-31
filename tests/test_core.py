#!/usr/bin/env python3
"""Core checks (the CLI is init / validate / build only): stack.yml schema and removed keys
(v0.7.0 self-hosted stack, v0.10.0 health_sources and the routes/tiers notification format), the
three commands and the removed ones, and alert-relay's base endpoints (Alertmanager / Grafana
webhooks, metrics, body limits, PagerDuty, the two tokens, refusing to start, config reload)."""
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

from keel_stack.config import REMOVED_KEYS, REMOVED_V010_KEYS, validate_against_schema  # noqa: E402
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
    with tempfile.TemporaryDirectory() as td:
        for p in sorted(glob.glob(str(REPO_ROOT / "examples" / "**" / "*stack.yml"), recursive=True)):
            rel = pathlib.Path(p).relative_to(REPO_ROOT)
            v = run_cli(["validate", "--config", p], pathlib.Path(td))
            check(f"keel-stack validate {rel}", v.returncode == 0, v.stderr[-400:])
            if "hub:" in pathlib.Path(p).read_text():
                b = run_cli(["build", "--config", p, "--out", str(pathlib.Path(td) / rel.parent.name)], pathlib.Path(td))
                check(f"keel-stack build {rel}", b.returncode == 0, b.stderr[-400:])
    for key in REMOVED_V010_KEYS:
        errs = validate_against_schema({"version": 1, key: []})
        check(f"key `{key}` removed in v0.10.0 is rejected with what to use instead", any("v0.10.0" in e and "CHANGELOG" in e for e in errs), str(errs))
    errs = validate_against_schema({"version": 1, "health_sources": [{"path": "x"}]})
    check("health_sources: the error says the health contract is gone and points at projects:", any("health.yml" in e and "projects:" in e for e in errs), str(errs))
    old = {"version": 1, "hub": {"routes": {"p0_prod": [{"channel": "feishu", "webhook": "${A}"}], "p1_ops": [{"channel": "slack", "webhook": "${B}"}],
                                            "p2_digest": [{"channel": "feishu", "webhook": "${C}"}]},
                                 "tiers": {"P0": {"route": "p0_prod", "mention": ["oncall"], "escalate": {"channel": "pagerduty", "routing_key": "${PD}"}},
                                           "P1": {"route": "p1_ops"}, "P2": {"route": "p2_digest", "digest": {"at": "08:30"}}},
                                 "mentions": {"oncall": {"feishu": "ou_x"}}}}
    errs = validate_against_schema(old)
    msg = errs[0] if errs else ""
    conv = yaml.safe_load(msg.split("becomes:\n", 1)[1].split("\nhub:", 1)[0]) if "becomes:" in msg else {}
    check("old hub.routes / tiers / mentions: the error prints the v0.10.0 notify block",
          conv.get("notify") == {"P0": [{"url": "${A}", "channel": "feishu", "at": ["ou_x"]}, {"channel": "pagerduty", "routing_key": "${PD}"}], "P1": ["${B}"], "P2": ["${C}"]}
          and "at: 08:30" in msg, msg)
    errs = validate_against_schema({"version": 1, "notify": {"provider": "feishu", "routes": {}}})
    check("pre-hub notify: {provider, routes} is rejected with the new form", any("pre-hub" in e and "P0" in e for e in errs), str(errs))


def section_cli() -> None:
    print("\n[2] the three commands (init / validate / build) and removed commands")
    from keel_stack.cli import REMOVED

    with tempfile.TemporaryDirectory() as td:
        tdir = pathlib.Path(td)
        p = run_cli(["--help"], tdir)
        check("--help lists exactly init, validate, build", "{init,validate,build}" in p.stdout and "doctor" not in p.stdout, p.stdout)
        for cmd in sorted(REMOVED):
            p = run_cli([cmd, "--anything"], tdir)
            check(f"`keel-stack {cmd}` exits 2 with a one-line hint", p.returncode == 2 and p.stderr.count("\n") == 1 and "keel-stack" in p.stderr, p.stderr)
        for example in ("minimal", "team"):
            d = tdir / example
            p = run_cli(["init", "--example", example, "--dir", str(d)], tdir)
            check(f"init --example {example} writes stack.yml + .env.example", p.returncode == 0 and (d / "stack.yml").is_file() and (d / ".env.example").is_file(), p.stderr)
            p = run_cli(["validate", "--config", str(d / "stack.yml")], tdir)
            check(f"the {example} starter validates", p.returncode == 0 and "OK" in p.stdout, p.stderr)
            p = run_cli(["build", "--config", str(d / "stack.yml")], tdir)
            check(f"the {example} starter builds", p.returncode == 0 and (d / "generated/hub/RUNNING.md").is_file(), p.stderr)
        (tdir / "minimal" / "stack.yml").write_text("# mine\n")
        p = run_cli(["init", "--dir", str(tdir / "minimal")], tdir)
        check("init never overwrites without --force", (tdir / "minimal" / "stack.yml").read_text() == "# mine\n" and "kept" in p.stderr)
        p = run_cli(["init", "--dir", str(tdir / "minimal"), "--force"], tdir)
        check("init --force overwrites", "# mine" not in (tdir / "minimal" / "stack.yml").read_text())
        team = (REPO_ROOT / "keel_stack" / "templates" / "team")
        check("the team template is the shipped example (examples/notification-hub)",
              (team / "stack.yml").read_text() == (REPO_ROOT / "examples" / "notification-hub" / "stack.yml").read_text()
              and sorted(f.name for f in (team / "mappings").iterdir()) == sorted(f.name for f in (REPO_ROOT / "examples" / "notification-hub" / "mappings").iterdir())
              and all(f.read_text() == (REPO_ROOT / "examples" / "notification-hub" / "mappings" / f.name).read_text() for f in (team / "mappings").iterdir())
              and all(f.read_text() == (REPO_ROOT / "examples" / "notification-hub" / "checks" / f.name).read_text() for f in (team / "checks").iterdir()))
        script = tdir / "team" / "checks" / "queue-depth.sh"
        check("init keeps the executable bit of probe scripts", script.is_file() and bool(script.stat().st_mode & 0o100), str(script))

        # validate: failures
        d = tdir / "minimal"

        def bad(mutate, needle: str, label: str) -> None:
            raw = yaml.safe_load((REPO_ROOT / "keel_stack" / "templates" / "minimal" / "stack.yml").read_text())
            mutate(raw)
            (d / "stack.yml").write_text(yaml.safe_dump(raw))
            p = run_cli(["validate", "--json", "--config", str(d / "stack.yml")], tdir)
            rep = json.loads(p.stdout or "{}")
            check(f"validate rejects {label}", p.returncode == 1 and any(needle in e for e in rep.get("errors", [])), json.dumps(rep.get("errors"))[:400])

        bad(lambda r: r["notify"].update(P1=["https://open.feishu.cn/open-apis/bot/v2/hook/x"]), "${VAR}", "a plaintext webhook")
        bad(lambda r: r["resources"].update(x={"provider": "nope"}), "no provider module", "an unregistered provider")
        bad(lambda r: r["resources"]["sentry-main"].update(used_by=["ghost"]), "ghost", "used_by pointing at an undeclared project")
        bad(lambda r: r["notify"].pop("P1"), "notify", "a level without webhooks")
        bad(lambda r: r["notify"].update(P0=[{"channel": "telegram", "bot_token": "${TG}"}]), "chat_id_env", "a named channel missing its settings")
        bad(lambda r: r["resources"].update(db={"provider": "supabase", "project_ref": "abcdefghijklmnopqrst", "credentials": {"secret_key": "${DB_KEY}"}, "pull": {"disk": {"P5": 1}}}),
            "P5", "a threshold not keyed P0/P1/P2")
        bad(lambda r: r["notify"]["P1"].append("${NOT_LISTED}"), "NOT_LISTED", ".env.example missing a variable")
        (d / "mappings").mkdir(exist_ok=True)
        (d / "mappings" / "broken.webhook.yml").write_text(yaml.safe_dump({"provider": "x", "kind": "webhook", "name": "x", "alert": {"alertname": "X", "severity": "P1"},
                                                                         "examples": [{"name": "e", "body": {"a": 1}, "expect": {"status": "firing", "labels": {"alertname": "Y"}}}]}))
        bad(lambda r: r["hub"].update(mappings=["mappings/broken.webhook.yml"]), "label alertname", "a mapping file whose examples fail")
        (d / "stack.yml").write_text("version: 1\nname: t\npresets: [minimal]\n")
        p = run_cli(["validate", "--config", str(d / "stack.yml")], tdir)
        check("validate rejects an old self-hosted stack.yml with the hint", p.returncode == 1 and "removed in keel-stack v0.7.0" in p.stderr, p.stderr)
        (d / ".env.example").unlink()
        raw = yaml.safe_load((REPO_ROOT / "keel_stack" / "templates" / "minimal" / "stack.yml").read_text())
        (d / "stack.yml").write_text(yaml.safe_dump(raw))
        p = run_cli(["build", "--config", str(d / "stack.yml")], tdir)
        check("build runs validate first (missing .env.example -> exit 1, nothing written)", p.returncode == 1 and ".env.example is missing" in p.stderr, p.stderr)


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


TOKENS = {"ALERT_RELAY_INGEST_TOKEN": "in-tok", "ALERT_RELAY_ADMIN_TOKEN": "ad-tok"}
INGEST = {"Authorization": "Bearer in-tok"}
ADMIN = {"Authorization": "Bearer ad-tok"}


def section_relay(mock: Mock) -> None:
    print("\n[4] alert-relay base endpoints")
    # refusing to start (fail closed)
    env = {k: v for k, v in os.environ.items() if not k.startswith("ALERT_RELAY_")}
    relay = str(REPO_ROOT / "services" / "alert-relay" / "app.py")
    for label, extra, needle in (("no tokens", {}, "ALERT_RELAY_INGEST_TOKEN is not set"),
                                 ("only the old shared token", {"ALERT_RELAY_WEBHOOK_TOKEN": "x"}, "was replaced in v0.10.0"),
                                 ("the same value twice", {"ALERT_RELAY_INGEST_TOKEN": "x", "ALERT_RELAY_ADMIN_TOKEN": "x"}, "must be different")):
        p = subprocess.run([sys.executable, relay], capture_output=True, text=True, env={**env, **extra, "ALERT_RELAY_PORT": "0"}, timeout=20)
        check(f"relay refuses to start with {label} (exit 2, says why)", p.returncode == 2 and needle in p.stderr, p.stderr[-300:])

    td = pathlib.Path(tempfile.mkdtemp())
    cfg_file = td / "config.json"
    routes = {"P0": [{"channel": "feishu", "webhook_env": "T_P0"}], "P1": [{"channel": "feishu", "webhook_env": "T_P1"}], "P2": [{"channel": "feishu", "webhook_env": "T_P1"}]}
    cfg_file.write_text(json.dumps({"stack_name": "core", "retry_delay_seconds": 0.01, "notify": routes}))
    os.environ.update({"ALERT_RELAY_CONFIG": str(cfg_file), "T_P0": f"{mock.url}/primary", "T_P1": f"{mock.url}/primary", **TOKENS})
    holder = relay_app.ConfigHolder(relay_app.load_config())
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), relay_app.make_handler(holder))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(path: str, payload: Any, headers: dict[str, str] | None = None) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(base + path, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def get(path: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
        try:
            with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers or {}), timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    try:
        hz = json.loads(get("/healthz")[1])
        check("GET /healthz is public and reports the config sha256", hz.get("status") == "ok" and hz.get("config_sha256") == hashlib.sha256(cfg_file.read_bytes()).hexdigest(), str(hz))
        mock.mode.update(primary="ok", n=0)
        mock.primary.clear()
        am = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "HighErrorRate", "severity": "critical", "service": "billing-api"},
                                              "annotations": {"summary": "5xx on billing-api", "runbook_url": "https://docs.acme.io/runbooks/billing"}, "startsAt": "2026-12-22T07:00:00Z"}]}
        # every protected endpoint: no token / wrong token / the other token -> 401
        guarded = [("POST", "/webhook/alertmanager", "ingest"), ("POST", "/webhook/grafana", "ingest"), ("POST", "/webhook/watchdog", "ingest"),
                   ("GET", "/heartbeat/x", "ingest"), ("POST", "/heartbeat/x", "ingest"),
                   ("POST", "/-/reload", "admin"), ("POST", "/digest/flush", "admin"), ("GET", "/digest", "admin"), ("GET", "/metrics", "admin")]
        for method, path, kind in guarded:
            other = ADMIN if kind == "ingest" else INGEST
            codes = []
            for hdr in ({}, {"Authorization": "Bearer wrong"}, other):
                codes.append(post(path, am, hdr)[0] if method == "POST" else get(path, hdr)[0])
            q = (post(path + "?token=" + ("in-tok" if kind == "ingest" else "ad-tok"), am)[0] if method == "POST" else get(path + "?token=" + ("in-tok" if kind == "ingest" else "ad-tok"))[0])
            check(f"{method} {path}: missing / wrong / {'admin' if kind == 'ingest' else 'ingest'} token and ?token= -> 401", codes == [401, 401, 401] and q == 401, f"{codes} {q}")
        check("no card was sent by any rejected request", not mock.primary, str(len(mock.primary)))
        code, res = post("/webhook/alertmanager", am, INGEST)
        card = mock.primary[-1]["card"] if mock.primary else {}
        check("/webhook/alertmanager -> red Feishu card with the runbook button", code == 200 and card.get("header", {}).get("template") == "red"
              and "https://docs.acme.io/runbooks/billing" in json.dumps(card), json.dumps(res))
        code, res = post("/webhook/grafana", {"status": "resolved", "alerts": [{"status": "resolved", "labels": {"alertname": "HighLatency", "severity": "P1", "service": "billing-api"},
                                                                                 "annotations": {"summary": "ok"}}]}, INGEST)
        check("/webhook/grafana resolved -> green card", code == 200 and mock.primary[-1]["card"]["header"]["template"] == "green")
        code, m_txt = get("/metrics", ADMIN)
        check("GET /metrics (admin token) exposes delivery counters", code == 200 and "keel_alert_relay_up 1" in m_txt and 'keel_alert_relay_deliveries_total{severity="P0",status="delivered"}' in m_txt, m_txt[:300])

        def raw_post(length: str, body: bytes = b"") -> int:
            conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            try:
                conn.putrequest("POST", "/webhook/alertmanager")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Authorization", "Bearer in-tok")
                conn.putheader("Content-Length", length)
                conn.endheaders(body)
                return conn.getresponse().status
            finally:
                conn.close()

        check("non-numeric Content-Length -> 400", raw_post("abc") == 400)
        check("oversized body -> 413", raw_post(str(relay_app.MAX_BODY_BYTES + 1)) == 413)
        check("invalid JSON -> 400", raw_post("5", b"{oops") == 400)
        # config reload: atomic swap
        cfg_file.write_text(json.dumps({"stack_name": "core-reloaded", "retry_delay_seconds": 0.01, "notify": routes}))
        code, res = post("/-/reload", {}, ADMIN)
        hz = json.loads(get("/healthz")[1])
        check("POST /-/reload (admin token) re-reads the config file", code == 200 and hz.get("stack") == "core-reloaded" and res.get("config_sha256") == hashlib.sha256(cfg_file.read_bytes()).hexdigest())
    finally:
        srv.shutdown()
    import keel_stack.notify as shared

    check("relay delivers through the shared keel_stack.notify", relay_app.notify is shared and not hasattr(relay_app, "build_payload"))
    # PagerDuty listed under P0 only
    cfg = dict(holder.get(), notify={"P0": [{"channel": "pagerduty", "routing_key_env": "PAGERDUTY_ROUTING_KEY", "url_env": "T_PD"}], "P1": [{"channel": "feishu", "webhook_env": "T_P1"}], "P2": []})
    os.environ.update({"PAGERDUTY_ROUTING_KEY": "rk-123", "T_PD": f"{mock.url}/pagerduty"})
    pd_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), relay_app.make_handler(cfg))
    threading.Thread(target=pd_srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{pd_srv.server_address[1]}"
    alert = {"status": "firing", "alerts": [{"status": "firing", "labels": {"alertname": "E", "severity": "P0", "service": "billing-api"}, "annotations": {"summary": "5xx"}}]}
    try:
        c3, r3 = post("/webhook/alertmanager", alert, INGEST)
        body = mock.pagerduty[-1] if mock.pagerduty else {}
        check("PagerDuty trigger with routing key", c3 == 200 and body.get("event_action") == "trigger" and body.get("routing_key") == "rk-123", json.dumps(r3))
        post("/webhook/alertmanager", {"status": "resolved", "alerts": [dict(alert["alerts"][0], status="resolved")]}, INGEST)
        check("PagerDuty resolve with the same dedup_key", mock.pagerduty[-1].get("event_action") == "resolve" and mock.pagerduty[-1].get("dedup_key") == body.get("dedup_key"))
        n = len(mock.pagerduty)
        p1 = {"alerts": [{"status": "firing", "labels": {"alertname": "E", "severity": "P1", "service": "billing-api"}, "annotations": {"summary": "slow"}}]}
        post("/webhook/alertmanager", p1, INGEST)
        check("a P1 alert never reaches the P0 paging channel", len(mock.pagerduty) == n, str(mock.pagerduty[n:]))
        os.environ["T_PD"] = f"{mock.url}/pagerduty-reject"
        c4, r4 = post("/webhook/alertmanager", alert, INGEST)
        check("PagerDuty non-success receipt -> 502", c4 == 502 and r4["results"][0]["delivered"] is False)
    finally:
        pd_srv.shutdown()
        for k in ("T_P0", "T_P1", "T_PD", "PAGERDUTY_ROUTING_KEY", "ALERT_RELAY_CONFIG", *TOKENS):
            os.environ.pop(k, None)


def section_offline() -> None:
    print("\n[0] the CLI never connects to anything")
    import re as _re

    mods = ["keel_stack/cli.py", "keel_stack/init.py", "keel_stack/validate.py", "keel_stack/config.py", "keel_stack/credentials.py"]
    # keel_stack/hub/plugins/ holds probe plugins: data and scripts run by keel-prober, never by the CLI
    mods += [str(p.relative_to(REPO_ROOT)) for p in (REPO_ROOT / "keel_stack" / "hub").rglob("*.py") if "plugins" not in p.relative_to(REPO_ROOT).parts]
    for rel in mods:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        hits = _re.findall(r"^\s*(?:import|from)\s+(urllib|socket|http\.client|requests|ssl)\b", text, _re.M)
        check(f"{rel}: no network library imported", not hits, str(hits))


def main() -> int:
    section_offline()
    section_schema()
    section_cli()
    mock = Mock()
    section_relay(mock)
    print(f"\nCore summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
