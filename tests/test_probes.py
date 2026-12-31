#!/usr/bin/env python3
"""Configurable probes (stack.yml `probes:`): validation, generated configs, keel-prober, LLM plugins.

  1 validation       every field of every type is checked offline, with a message that says what to write
  2 build            blackbox modules / scrape jobs / rules / prober config per type; no credential values
  3 keel-prober      contract (exit code + JSON line), timeouts kill the process group, env isolation,
                     metrics, token (fail closed), schedule (a hanging probe does not block the others)
  4 plugins          llm-anthropic and llm-openai-compatible against mock endpoints
No external service is contacted.
"""
from __future__ import annotations

import copy
import http.server
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "services" / "prober"))

from keel_stack.hub.build import build_files  # noqa: E402
from keel_stack.hub.model import load_hub  # noqa: E402
import app as prober  # noqa: E402

PASSED = 0
FAILED = 0
TEAM = REPO_ROOT / "examples" / "notification-hub"
PLUGINS = REPO_ROOT / "keel_stack" / "hub" / "plugins"


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name} :: {detail}", file=sys.stderr)


def stack_dir() -> pathlib.Path:
    td = pathlib.Path(tempfile.mkdtemp(prefix="keel-probes-"))
    for item in ("stack.yml", ".env.example", "mappings", "checks"):
        src = TEAM / item
        (shutil.copytree if src.is_dir() else shutil.copy)(src, td / item)
    return td


def raw_team() -> dict:
    return yaml.safe_load((TEAM / "stack.yml").read_text(encoding="utf-8"))


def errors_for(probes: dict, base: pathlib.Path | None = None) -> list[str]:
    raw = raw_team()
    raw["probes"] = probes
    return load_hub(raw, base or TEAM).errors


# ---------------------------------------------------------------------------
def section_validation() -> None:
    print("\n[1] validation")
    hub = load_hub(raw_team(), TEAM)
    check("the team example (every probe type) validates", not hub.errors, str(hub.errors))
    cases = [
        ("type and use together", {"x": {"type": "http", "use": "llm-anthropic", "url": "https://a"}}, "exactly one of type"),
        ("neither type nor use", {"x": {"url": "https://a"}}, "exactly one of type"),
        ("unknown type", {"x": {"type": "icmp", "target": "a"}}, "type: one of"),
        ("unknown plugin", {"x": {"use": "nope"}}, "no plugin 'nope'"),
        ("bad name", {"X Y": {"type": "tcp", "target": "a:1"}}, "names use"),
        ("http needs url", {"x": {"type": "http"}}, "url: required"),
        ("http url scheme", {"x": {"type": "http", "url": "ftp://a"}}, "http:// or https://"),
        ("unknown key", {"x": {"type": "tcp", "target": "a:1", "url": "https://a"}}, "x.url: unknown key"),
        ("bad level", {"x": {"type": "tcp", "target": "a:1", "level": "P5"}}, "level: P0, P1 or P2"),
        ("bad duration", {"x": {"type": "tcp", "target": "a:1", "every": "soon"}}, "invalid duration"),
        ("every too short", {"x": {"type": "tcp", "target": "a:1", "every": "5s"}}, "at least 10s"),
        ("timeout >= every", {"x": {"type": "tcp", "target": "a:1", "every": "30s", "timeout": "30s"}}, "shorter than every"),
        ("project not declared", {"x": {"type": "tcp", "target": "a:1", "project": "ghost"}}, "'ghost' is not declared"),
        ("unknown expect key", {"x": {"type": "tcp", "target": "a:1", "expect": {"status": [200]}}}, "expect.status: unknown for tcp"),
        ("bad status codes", {"x": {"type": "http", "url": "https://a", "expect": {"status": ["ok"]}}}, "HTTP status codes"),
        ("bad body regex", {"x": {"type": "http", "url": "https://a", "expect": {"body_regex": "("}}}, "body_regex"),
        ("bad method", {"x": {"type": "http", "url": "https://a", "method": "FETCH"}}, "an HTTP method"),
        ("partial ${VAR} in a header", {"x": {"type": "http", "url": "https://a", "headers": {"X-Key": "k-${K}"}}}, "a secret header is either"),
        ("${VAR} in the body", {"x": {"type": "http", "url": "https://a", "body": "{\"k\": \"${K}\"}"}}, "the body is sent as written"),
        ("tcp target host:port", {"x": {"type": "tcp", "target": "db.internal"}}, "host:port"),
        ("tls target host:port", {"x": {"type": "tls", "target": "https://a"}}, "host:port"),
        ("bad expire_days", {"x": {"type": "tls", "target": "a:443", "expire_days": {"P9": 3}}}, "days per level"),
        ("dns record", {"x": {"type": "dns", "target": "a.example.com", "record": "XYZ"}}, "record: one of"),
        ("dns server", {"x": {"type": "dns", "target": "a.example.com", "server": "8.8.8.8"}}, "host:port of a DNS resolver"),
        ("script must exist", {"x": {"type": "script", "run": "./checks/missing.sh"}}, "not found"),
        ("script inside the stack dir", {"x": {"type": "script", "run": "../../etc/passwd"}}, "must be inside the directory"),
        ("script args without secrets", {"x": {"type": "script", "run": "./checks/queue-depth.sh", "args": ["${K}"]}}, "plain strings"),
        ("script env: whole ${VAR}", {"x": {"type": "script", "run": "./checks/queue-depth.sh", "env": {"A": "x${K}"}}}, "one ${VAR} reference"),
        ("plugin: missing required parameter", {"x": {"use": "llm-anthropic", "with": {"model": "m"}}}, "with.api_key: required"),
        ("plugin: secret parameter as a literal", {"x": {"use": "llm-anthropic", "with": {"model": "m", "api_key": "sk-live"}}}, "must be a ${VAR} reference"),
        ("plugin: unknown parameter", {"x": {"use": "llm-anthropic", "with": {"model": "m", "api_key": "${K}", "temp": 1}}}, "has no parameter 'temp'"),
        ("reserved label", {"x": {"type": "tcp", "target": "a:1", "labels": {"severity": "P0"}}}, "reserved label"),
    ]
    for label, probes, needle in cases:
        errs = errors_for(probes)
        check(f"rejects {label}", any(needle in e for e in errs), str(errs))


def section_build() -> None:
    print("\n[2] build: modules, jobs, rules, prober config")
    hub, files = build_files(raw_team(), TEAM)
    check("team example builds", not hub.errors and bool(files), str(hub.errors))
    bb = yaml.safe_load(files["blackbox/blackbox.yml"])["modules"]
    login = bb.get("probe_shopkit_login", {})
    http = login.get("http", {})
    check("http: method, status, body, body assertion", http.get("method") == "POST" and http.get("valid_status_codes") == [200]
          and http.get("body") == '{"ping": true}' and http.get("fail_if_body_not_matches_regexp") == ['"ok":true'], json.dumps(login))
    check("http: Authorization Bearer ${VAR} -> credentials_file, plain headers kept",
          http.get("authorization") == {"type": "Bearer", "credentials_file": "/run/secrets/probe_shopkit_login_authorization"}
          and http.get("headers") == {"Content-Type": "application/json"}, json.dumps(http))
    check("tcp module", bb.get("probe_ledger_db", {}).get("prober") == "tcp")
    tls = bb.get("probe_nichepop_cert", {})
    check("tls module: tcp + tls + server name", tls.get("prober") == "tcp" and tls["tcp"].get("tls") is True and tls["tcp"]["tls_config"]["server_name"] == "nichepop.com", json.dumps(tls))
    dns = bb.get("probe_nichepop_dns", {})
    check("dns module: query name, type, non-empty answer", dns.get("dns", {}).get("query_name") == "nichepop.com" and dns["dns"]["query_type"] == "A"
          and dns["dns"]["validate_answer_rrs"]["fail_if_none_matches_regexp"] == [".+"], json.dumps(dns))
    check("the shorthand projects.*.probes module is still there", "http_2xx" in bb)
    prom = yaml.safe_load(files["prometheus/prometheus.yml"])
    jobs = {j["job_name"]: j for j in prom["scrape_configs"]}
    j = jobs.get("probe/shopkit-login", {})
    check("one scrape job per probe: interval = every, timeout > module timeout, labels probe + project",
          j.get("scrape_interval") == "1m" and j.get("scrape_timeout") == "11s" and j["params"]["module"] == ["probe_shopkit_login"]
          and j["static_configs"][0]["labels"] == {"probe": "shopkit-login", "project": "shopkit"}, json.dumps(j))
    check("dns job scrapes the resolver (default 1.1.1.1:53)", jobs.get("probe/nichepop-dns", {}).get("static_configs", [{}])[0].get("targets") == ["1.1.1.1:53"])
    pj = jobs.get("hub/prober", {})
    check("keel-prober job with its token file", pj.get("authorization", {}).get("credentials_file") == "/run/secrets/prober_token"
          and pj["static_configs"][0]["targets"] == ["keel-prober:9116"], json.dumps(pj))
    rules = yaml.safe_load(files["prometheus/rules/hub.rules.yml"])
    by = {g["name"]: g["rules"] for g in rules["groups"]}
    lr = by.get("probe-shopkit-login", [])
    failed = next((r for r in lr if r["alert"] == "ProbeFailed"), {})
    check("ProbeFailed at the probe's level after `for`", failed.get("expr") == 'probe_success{job="probe/shopkit-login"} == 0' and failed.get("for") == "3m"
          and failed["labels"]["severity"] == "P1" and failed["labels"]["probe"] == "shopkit-login" and failed["labels"]["project"] == "shopkit", json.dumps(failed))
    check("ProbeSlow from expect.max_latency", any(r["alert"] == "ProbeSlow" and r["expr"].endswith("> 2") for r in lr), json.dumps(lr))
    db = next(r for r in by["probe-ledger-db"] if r["alert"] == "ProbeFailed")
    check("default for = one `every` (two failed checks in a row)", db.get("for") == "1m" and db["labels"]["severity"] == "P0", json.dumps(db))
    cert = [r for r in by["probe-nichepop-cert"] if r["alert"] == "CertificateExpiring"]
    check("tls: CertificateExpiring bands from expire_days", {r["labels"]["severity"] for r in cert} == {"P1", "P0"}
          and any("< 14" in r["expr"] and ">= 3" in r["expr"] for r in cert), json.dumps(cert))
    cl = by.get("probe-claude", [])
    check("prober probe: ProbeFailed on keel_probe_success, message from keel_probe_info", any(r["alert"] == "ProbeFailed" and "keel_probe_success" in r["expr"]
          and "keel_probe_info" in r["annotations"].get("description", "") for r in cl), json.dumps(cl))
    check("prober probe: ProbeStale when results stop (or never came)", any(r["alert"] == "ProbeStale" and "absent(" in r["expr"] for r in cl))
    check("ProbeRunnerDown covers blackbox and keel-prober scrapes", any(r["alert"] == "ProbeRunnerDown" for r in by.get("probe-runners", [])))
    am = yaml.safe_load(files["alertmanager/alertmanager.yml"])
    check("Alertmanager: a failed probe hides its slow / certificate alerts", any(i["source_matchers"] == ['alertname="ProbeFailed"'] and i["equal"] == ["probe"] for i in am["inhibit_rules"]))
    cfg = json.loads(files["prober/config.json"])
    pc = {p["name"]: p for p in cfg["probes"]}
    check("prober config: only script and plugin probes", set(pc) == {"claude", "queue-depth"}, str(set(pc)))
    check("plugin command points into the image, secret param from the environment",
          pc["claude"]["command"] == ["python3", "/app/plugins/llm-anthropic/check.py"] and pc["claude"]["env"]["KEEL_PARAM_API_KEY"] == {"from_env": "ANTHROPIC_API_KEY"}
          and pc["claude"]["env"]["KEEL_PARAM_MAX_LATENCY_SECONDS"] == {"value": "15"}, json.dumps(pc["claude"]))
    check("script command points into the mounted stack dir, env by name only",
          pc["queue-depth"]["command"] == ["/etc/keel-prober/stack/checks/queue-depth.sh"] and pc["queue-depth"]["env"]["QUEUE_TOKEN"] == {"from_env": "QUEUE_TOKEN"}
          and pc["queue-depth"]["every_seconds"] == 300 and pc["queue-depth"]["timeout_seconds"] == 30, json.dumps(pc["queue-depth"]))
    env = files[".env.example"]
    check(".env.example lists the probe variables and KEEL_PROBER_TOKEN", all(f"{v}=" in env for v in ("SHOPKIT_PROBE_TOKEN", "ANTHROPIC_API_KEY", "QUEUE_TOKEN", "KEEL_PROBER_TOKEN")), env)
    run = files["RUNNING.md"]
    check("RUNNING.md: prober image, mounts, secret files per container", "keel-stack-prober:" in run and "/etc/keel-prober/stack" in run
          and "probe_shopkit_login_authorization` <- `SHOPKIT_PROBE_TOKEN` (blackbox_exporter" in run and "prober_token` <- `KEEL_PROBER_TOKEN`" in run, run[:2500])
    # no credential value anywhere
    sentinels = {v: f"SENTINEL-{i}-secret" for i, v in enumerate(hub.env_vars())}
    old = {k: os.environ.get(k) for k in sentinels}
    os.environ.update(sentinels)
    try:
        _, files2 = build_files(raw_team(), TEAM)
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
    check("no credential value in any rendered file (probes included)", not [f for f, t in files2.items() if "SENTINEL-" in t])
    # a header that is entirely ${VAR} -> http_headers files; a team plugin from plugins/
    td = stack_dir()
    (td / "plugins" / "redis-ping").mkdir(parents=True)
    (td / "plugins" / "redis-ping" / "plugin.yml").write_text(yaml.safe_dump({"name": "redis-ping", "command": ["sh", "check.sh"],
                                                                             "params": {"url": {"required": True, "secret": True}, "key": {"default": "health"}}}))
    (td / "plugins" / "redis-ping" / "check.sh").write_text("#!/bin/sh\necho '{\"ok\": true}'\n")
    raw = raw_team()
    raw["probes"] = {"api-key": {"type": "http", "url": "https://a.example.com", "headers": {"X-Api-Key": "${API_KEY}"}},
                     "cache": {"use": "redis-ping", "with": {"url": "${REDIS_URL}"}, "every": "2m"}}
    hub3, files3 = build_files(raw, td)
    check("team plugin from plugins/ + whole-${VAR} header build", not hub3.errors, str(hub3.errors))
    if not hub3.errors:
        mod = yaml.safe_load(files3["blackbox/blackbox.yml"])["modules"]["probe_api_key"]["http"]
        check("header ${VAR} -> http_headers files (blackbox reads the file)", mod.get("http_headers") == {"X-Api-Key": {"files": ["/run/secrets/probe_api_key_x_api_key"]}}, json.dumps(mod))
        c = json.loads(files3["prober/config.json"])["probes"][0]
        check("team plugin command points into the mounted stack dir, defaults applied",
              c["command"] == ["sh", "/etc/keel-prober/stack/plugins/redis-ping/check.sh"] and c["env"]["KEEL_PARAM_KEY"] == {"value": "health"}
              and c["env"]["KEEL_PARAM_URL"] == {"from_env": "REDIS_URL"}, json.dumps(c))
    # demo mode shortens `for`
    raw = raw_team()
    raw["hub"]["demo"] = True
    h = load_hub(raw, TEAM)
    check("demo mode caps `for` at 30s", all(p.for_ <= 30 for p in h.probes))


# ---------------------------------------------------------------------------
def write_script(td: pathlib.Path, name: str, body: str) -> str:
    p = td / name
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(0o755)
    return str(p)


def section_prober() -> None:
    print("\n[3] keel-prober")
    td = pathlib.Path(tempfile.mkdtemp(prefix="keel-prober-"))
    ok = write_script(td, "ok.sh", 'echo noise\necho \'{"ok": true, "message": "fine", "latency_ms": 250, "metrics": {"depth": 7}}\'\n')
    r = prober.run_probe({"name": "a", "command": [ok], "timeout_seconds": 5})
    check("exit 0 + JSON ok: success, message, latency and metrics", r["ok"] and r["message"] == "fine" and r["latency"] == 0.25 and r["metrics"] == {"depth": 7.0}, str(r))
    soft = write_script(td, "soft.sh", 'echo \'{"ok": false, "message": "queue depth 5000"}\'\n')
    r = prober.run_probe({"name": "b", "command": [soft], "timeout_seconds": 5})
    check("exit 0 but ok: false -> failed with the message", not r["ok"] and r["message"] == "queue depth 5000", str(r))
    bad = write_script(td, "bad.sh", 'echo "connection refused" >&2\nexit 3\n')
    r = prober.run_probe({"name": "c", "command": [bad], "timeout_seconds": 5})
    check("non-zero exit without JSON -> failed, last stderr line as message", not r["ok"] and r["code"] == 3 and r["message"] == "connection refused", str(r))
    plain = write_script(td, "plain.sh", "exit 0\n")
    check("exit 0 without output -> success", prober.run_probe({"name": "d", "command": [plain], "timeout_seconds": 5})["ok"])
    marker = td / "child-alive"
    hang = write_script(td, "hang.sh", f'(sleep 3; touch {marker}) &\nsleep 30\n')
    t0 = time.monotonic()
    r = prober.run_probe({"name": "e", "command": [hang], "timeout_seconds": 1})
    took = time.monotonic() - t0
    time.sleep(3.5)
    check("timeout: failed after ~timeout, whole process group killed", not r["ok"] and r["timed_out"] and took < 3 and "timed out after 1s" in r["message"]
          and not marker.exists(), f"{r} took={took:.1f} child_survived={marker.exists()}")
    r = prober.run_probe({"name": "f", "command": [str(td / "nope.sh")], "timeout_seconds": 5})
    check("missing script -> failed result, no crash", not r["ok"] and "cannot start" in r["message"], str(r))
    envs = write_script(td, "env.sh", 'echo "{\\"ok\\": true, \\"message\\": \\"tok=${KEEL_PROBER_TOKEN:-none} secret=$QUEUE_TOKEN mode=$MODE name=$KEEL_PROBE_NAME\\"}"\n')
    r = prober.run_probe({"name": "g", "command": [envs], "timeout_seconds": 5, "env": {"QUEUE_TOKEN": {"from_env": "T_QUEUE"}, "MODE": {"value": "fast"}}},
                         {"PATH": os.environ.get("PATH", ""), "T_QUEUE": "q-1", "KEEL_PROBER_TOKEN": "prober-secret", "OTHER_SECRET": "x"})
    check("probe env: only named variables (from_env / value), never the prober token", r["message"] == "tok=none secret=q-1 mode=fast name=g", str(r))
    # metrics
    prober.RESULTS.record("api", {"ok": False, "message": 'bad "quote"\nnewline', "metrics": {"depth": 3.0}, "latency": None, "duration": 0.5, "code": 1, "timed_out": False})
    m = prober.render_metrics()
    check("metrics: success, latency, info with escaped message, custom metrics, run counter",
          'keel_probe_success{probe="api"} 0' in m and 'keel_probe_latency_seconds{probe="api"} 0.500' in m and 'message="bad \\"quote\\" newline"' in m
          and 'keel_probe_metric{probe="api",name="depth"} 3' in m and 'keel_probe_runs_total{probe="api",result="failure"} 1' in m, m)
    # HTTP + token
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), prober.make_handler("p-tok"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(path: str, hdr: dict | None = None) -> int:
        try:
            with urllib.request.urlopen(urllib.request.Request(base + path, headers=hdr or {}), timeout=5) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    check("/healthz is public", get("/healthz") == 200)
    check("/metrics needs the token (missing / wrong -> 401)", get("/metrics") == 401 and get("/metrics", {"Authorization": "Bearer nope"}) == 401
          and get("/metrics", {"Authorization": "Bearer p-tok"}) == 200)
    srv.shutdown()
    env = {k: v for k, v in os.environ.items() if k != "KEEL_PROBER_TOKEN"}
    p = subprocess.run([sys.executable, str(REPO_ROOT / "services" / "prober" / "app.py")], capture_output=True, text=True, env=env, timeout=20)
    check("prober refuses to start without KEEL_PROBER_TOKEN", p.returncode == 2 and "KEEL_PROBER_TOKEN is not set" in p.stderr, p.stderr)
    # schedule: a hanging probe does not delay a fast one; reload replaces the set
    fast = write_script(td, "fast.sh", 'echo \'{"ok": true}\'\n')
    cfg = {"max_concurrency": 4, "probes": [{"name": "fast", "command": [fast], "every_seconds": 1, "timeout_seconds": 0.8},
                                            {"name": "slow", "command": [hang], "every_seconds": 1, "timeout_seconds": 0.9}]}
    prober.RESULTS.forget_except(set())
    sched = prober.Scheduler()
    sched.apply(cfg)
    time.sleep(3.2)
    runs = dict(prober.RESULTS.runs)
    check("each probe on its own schedule; a hanging probe times out without blocking the other",
          runs.get(("fast", "success"), 0) >= 2 and runs.get(("slow", "timeout"), 0) >= 1, str(runs))
    sched.apply({"probes": [{"name": "fast", "command": [fast], "every_seconds": 1, "timeout_seconds": 0.8}]})
    time.sleep(0.3)
    check("reload drops probes that left the config", set(prober.RESULTS.last) <= {"fast"}, str(set(prober.RESULTS.last)))
    sched.stop()


# ---------------------------------------------------------------------------
class LLMMock:
    def __init__(self) -> None:
        self.mode = "ok"
        self.requests: list[dict] = []
        mock = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0") or 0)) or b"{}")
                mock.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                if mock.mode == "slow":
                    time.sleep(1.5)
                if mock.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:9/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if mock.mode == "error":
                    status, out = 401, {"error": {"message": "invalid x-api-key"}}
                elif mock.mode == "empty":
                    status, out = 200, ({"content": [], "stop_reason": "max_tokens"} if self.path.endswith("/messages")
                                        else {"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})
                elif self.path.endswith("/v1/messages"):
                    status, out = 200, {"content": [{"type": "text", "text": "OK"}], "usage": {"output_tokens": 1}, "stop_reason": "end_turn"}
                else:
                    status, out = 200, {"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}], "usage": {"completion_tokens": 1}}
                raw = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


def run_plugin(plugin: str, params: dict, mock_env: dict | None = None) -> dict:
    env = {f"KEEL_PARAM_{k.upper()}": str(v) for k, v in params.items()}
    spec = {"name": plugin, "command": [sys.executable, str(PLUGINS / plugin / "check.py")], "timeout_seconds": 10,
            "env": {k: {"value": v} for k, v in env.items()}}
    return prober.run_probe(spec, {"PATH": os.environ.get("PATH", ""), **(mock_env or {})})


def section_plugins() -> None:
    print("\n[4] LLM plugins (mock endpoints)")
    mock = LLMMock()
    a = {"model": "claude-haiku-5-5", "api_key": "sk-ant-secret", "base_url": mock.url}
    r = run_plugin("llm-anthropic", a)
    req = mock.requests[-1] if mock.requests else {}
    check("llm-anthropic: healthy -> ok, latency and output tokens", r["ok"] and r["latency"] is not None and r["metrics"].get("output_tokens") == 1, str(r))
    check("llm-anthropic: Messages API request (x-api-key, anthropic-version, model, tiny max_tokens)",
          req.get("path") == "/v1/messages" and req["headers"].get("x-api-key") == "sk-ant-secret" and req["headers"].get("anthropic-version") == "2023-06-01"
          and req["body"].get("model") == "claude-haiku-5-5" and req["body"].get("max_tokens") == 16, json.dumps(req)[:400])
    mock.mode = "error"
    r = run_plugin("llm-anthropic", a)
    check("llm-anthropic: HTTP 401 -> failed, message has the error, never the key", not r["ok"] and "HTTP 401" in r["message"] and "invalid x-api-key" in r["message"]
          and "sk-ant-secret" not in r["message"], str(r))
    mock.mode = "empty"
    r = run_plugin("llm-anthropic", a)
    check("llm-anthropic: empty reply -> failed", not r["ok"] and "empty reply" in r["message"], str(r))
    mock.mode = "slow"
    r = run_plugin("llm-anthropic", {**a, "max_latency_seconds": 1})
    check("llm-anthropic: slower than max_latency -> failed", not r["ok"] and "max 1s" in r["message"], str(r))
    mock.mode = "redirect"
    r = run_plugin("llm-anthropic", a)
    check("llm-anthropic: a redirect is not followed -> failed", not r["ok"] and "HTTP 302" in r["message"], str(r))
    r = run_plugin("llm-anthropic", {**a, "api_key": ""})
    check("llm-anthropic: empty api_key -> failed with a clear message", not r["ok"] and "api_key" in r["message"], str(r))
    mock.mode = "ok"
    o = {"model": "gpt-x", "api_key": "sk-oa", "base_url": mock.url + "/v1"}
    r = run_plugin("llm-openai-compatible", o)
    req = mock.requests[-1]
    check("llm-openai-compatible: healthy -> ok; /chat/completions with Bearer key", r["ok"] and req["path"] == "/v1/chat/completions"
          and req["headers"].get("authorization") == "Bearer sk-oa" and req["body"]["model"] == "gpt-x", f"{r} {req}")
    r = run_plugin("llm-openai-compatible", {"model": "local", "base_url": mock.url + "/v1"})
    check("llm-openai-compatible: no api_key -> no Authorization header (local endpoints)", r["ok"] and "authorization" not in mock.requests[-1]["headers"], str(r))
    mock.mode = "empty"
    r = run_plugin("llm-openai-compatible", o)
    check("llm-openai-compatible: empty reply -> failed", not r["ok"] and "empty reply" in r["message"], str(r))
    mock.mode = "error"
    r = run_plugin("llm-openai-compatible", o)
    check("llm-openai-compatible: HTTP error -> failed", not r["ok"] and "HTTP 401" in r["message"] and "sk-oa" not in r["message"], str(r))
    mock.srv.shutdown()


def main() -> int:
    section_validation()
    section_build()
    section_prober()
    section_plugins()
    print(f"\nProbes summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
