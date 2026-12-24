#!/usr/bin/env python3
"""Notification hub: build generator, model validation, and the shared conformance cases of
each seam (docs/notification-hub.md §18):

  1 metric sources   every provider module: signals well-formed, demo samples cover the metrics
  2 event sources    every mapping (built-in + examples/notification-hub/mappings) passes its examples
  3 email sources    HTTP JSON, raw RFC 822, IMAP poller, generated Cloudflare Worker (node)
  4 alert engine     relay -> Alertmanager API v2 alert shape; drill + silence against a mock API
  5 channels         tests/test_channels.py
  6 deploy targets   compose and grafana-cloud render from one model; shared files identical;
                     grafana-cloud deploy uploads rules + Alertmanager config (mock), token in memory only
Threshold behaviour of every module is checked with promtool in tests/upstream_validate.py.
"""
from __future__ import annotations

import copy
import glob
import http.server
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "services" / "alert-relay"))

from keel_stack import ingest  # noqa: E402
from keel_stack.config import validate_against_schema  # noqa: E402
from keel_stack.hub import cli_hub  # noqa: E402
from keel_stack.hub.build import build_files  # noqa: E402
from keel_stack.hub.model import load_hub, load_modules  # noqa: E402
from keel_stack.hub.targets import TARGETS  # noqa: E402
from keel_stack.hub.targets.grafana_cloud import TOKEN_PLACEHOLDER  # noqa: E402

PASSED = 0
FAILED = 0
DEMO = REPO_ROOT / "examples" / "notification-hub" / "demo" / "stack.yml"
TEAM = REPO_ROOT / "examples" / "notification-hub" / "stack.yml"


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name} :: {detail}", file=sys.stderr)


def raw_of(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


class Mock:
    """Records requests; answers by path prefix."""

    def __init__(self, routes: dict | None = None) -> None:
        self.requests: list[dict] = []
        self.routes = routes or {}
        rec = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(n) if n else b""
                rec.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body})
                status, text = 200, "{}"
                for prefix, ans in rec.routes.items():
                    if self.path.startswith(prefix):
                        status, text = ans(self, body) if callable(ans) else ans
                        break
                raw = text.encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            do_GET = do_POST = do_DELETE = do_PUT = _do

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"


# ---------------------------------------------------------------------------
def section_build() -> None:
    print("\n[1] build: examples, determinism, no credentials")
    for label, path in (("demo", DEMO), ("team", TEAM)):
        raw = raw_of(path)
        check(f"{label}: stack.yml passes the schema", validate_against_schema(raw) == [], str(validate_against_schema(raw)))
        hub, files = build_files(raw, path.parent)
        check(f"{label}: builds without errors", not hub.errors and bool(files), str(hub.errors))
        hub2, files2 = build_files(raw, path.parent)
        check(f"{label}: deterministic", files == files2)
        for need in ("prometheus/prometheus.yml", "prometheus/rules/hub.rules.yml", "alertmanager/alertmanager.yml", "relay/config.json", ".env.example", "RUNNING.md"):
            check(f"{label}: renders {need}", need in files)
        check(f"{label}: no Compose file or relay build context (keel-stack does not run containers)",
              not any(f.endswith(("docker-compose.yml", "compose.yml")) or f.startswith("alert-relay-src/") for f in files), str(sorted(files)))
        # no credential values: set sentinels in the environment and make sure none leaks
        sentinels = {v: f"SENTINEL-{i}-secret" for i, v in enumerate(hub.env_vars())}
        old = {k: os.environ.get(k) for k in sentinels}
        os.environ.update(sentinels)
        try:
            _, files3 = build_files(raw, path.parent)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        leaked = [f for f, txt in files3.items() if "SENTINEL-" in txt]
        check(f"{label}: no credential value in any rendered file", not leaked, str(leaked))
    hub, files = build_files(raw_of(TEAM), TEAM.parent)
    relay = json.loads(files["relay/config.json"])
    check("team: P0 fans out to feishu + telegram with mentions", [e["channel"] for e in relay["routes"]["p0_prod"]] == ["feishu", "telegram"]
          and relay["routes"]["p0_prod"][0].get("mention") == ["ou_0123456789abcdef"])
    check("team: team mapping file loaded (/ingest/acme-billing)", any(m.get("name") == "acme-billing" for m in relay["ingest"]["mappings"]))
    check("team: lookups resources.by_id and projects.by_alias", relay["ingest"]["lookups"]["resources.by_id"]["abcdefghijklmnopqrst"] == "supabase-main"
          and relay["ingest"]["lookups"]["projects.by_alias"]["nichepop-backend"] == "nichepop")
    check("team: email worker generated (cloudflare-worker)", "email-worker/worker.js" in files and "email-worker/wrangler.toml" in files)
    check("team: native resource gets no scrape job", "betterstack" not in files["prometheus/prometheus.yml"])
    rules = yaml.safe_load(files["prometheus/rules/hub.rules.yml"])
    names = {r["alert"] for g in rules["groups"] for r in g["rules"]}
    for a in ("SupabaseDiskUsageHigh", "UpstashStorageHigh", "ResendQuotaHigh", "ProbeDown", "CertificateExpiring", "HeartbeatMissed", "Watchdog", "MetricsSourceDown"):
        check(f"team: rule {a}", a in names)
    disk = [r for g in rules["groups"] for r in g["rules"] if r["alert"] == "SupabaseDiskUsageHigh"]
    check("team: disk P1 band >= 0.8 < 0.95 and P0 >= 0.95", any(r["labels"]["severity"] == "P1" and ">= 0.8 < 0.95" in r["expr"] for r in disk)
          and any(r["labels"]["severity"] == "P0" and r["expr"].endswith(">= 0.95") for r in disk))
    am = yaml.safe_load(files["alertmanager/alertmanager.yml"])
    p0 = next(r for r in am["route"]["routes"] if r["matchers"] == ['severity="P0"'])
    check("team: P0 repeats every 30m", p0["repeat_interval"] == "30m")
    check("team: metric inhibits event with same alertname+resource", any(i.get("equal") == ["alertname", "resource"] for i in am["inhibit_rules"]))
    sev_rules = [i for i in am["inhibit_rules"] if any("severity" in m for m in i["source_matchers"])]
    check("team: severity inhibition only between metrics (two Sentry issues never hide each other)",
          sev_rules and all('signal="metric"' in i["source_matchers"] and 'signal="metric"' in i["target_matchers"] for i in sev_rules if 'signal="event"' not in i["target_matchers"]))
    # CLI
    td = tempfile.mkdtemp()
    shutil.copy(DEMO, pathlib.Path(td) / "stack.yml")
    cfg = str(pathlib.Path(td) / "stack.yml")
    ns = types.SimpleNamespace(config=cfg, out=None, check=False)
    check("cli build writes generated/hub", cli_hub.cmd_build(ns) == 0 and (pathlib.Path(td) / "generated/hub/relay/config.json").is_file())
    ns.check = True
    check("cli build --check: up to date", cli_hub.cmd_build(ns) == 0)
    (pathlib.Path(td) / "generated/hub/relay/config.json").write_text("{}")
    check("cli build --check: drift -> 1", cli_hub.cmd_build(ns) == 1)
    ns.check = False
    cli_hub.cmd_build(ns)
    dep = cli_hub.cmd_deploy(types.SimpleNamespace(config=cfg, yes=True))
    check("deploy on a self-hosted hub explains that keel-stack no longer starts containers (exit 2)", dep == 2)
    raw = raw_of(DEMO)
    raw["hub"]["target"] = "compose"
    h = load_hub(raw, DEMO.parent)
    check("hub.target: compose -> self-hosted with a migration warning", h.target == "self-hosted" and any("docs/notification-hub-run.md" in w for w in h.warnings))
    raw = raw_of(DEMO)
    raw["hub"]["endpoints"] = {"alertmanager": "am.internal:9093", "relay": "relay.internal:9095"}
    raw["hub"]["secrets_dir"] = "/etc/hub-secrets"
    _, f2 = build_files(raw, DEMO.parent)
    check("hub.endpoints / secrets_dir flow into the generated configs", "am.internal:9093" in f2["prometheus/prometheus.yml"] and "relay.internal:9095" in f2["alertmanager/alertmanager.yml"]
          and "/etc/hub-secrets/relay_token" in f2["alertmanager/alertmanager.yml"] and json.loads(f2["relay/config.json"])["ingest"]["alertmanager_url"] == "http://am.internal:9093")

    # test-only Compose (tests/e2e, used by the hub-e2e CI job): guardrails, pinned images, works with the build output
    from keel_stack.hub.images import IMAGES

    ref = REPO_ROOT / "tests" / "e2e" / "docker-compose.yml"
    compose = yaml.safe_load(ref.read_text(encoding="utf-8"))
    for name, svc in compose["services"].items():
        ok = svc.get("restart") == "unless-stopped" and svc.get("mem_limit") and svc.get("healthcheck") and (svc.get("logging") or {}).get("options", {}).get("max-file") == "3"
        check(f"e2e compose: {name} has restart / mem_limit / logging / healthcheck", bool(ok))
    ref_images = {svc["image"].replace("${KEEL_STACK_RELAY_IMAGE:-", "").rstrip("}") for svc in compose["services"].values()}
    want = {v for k, v in IMAGES.items() if k != "alloy"}
    check("e2e compose pins exactly the images in keel_stack/hub/images.py", ref_images == want, f"{sorted(ref_images)} vs {sorted(want)}")
    tools = (REPO_ROOT / "tests" / "install_upstream_tools.sh").read_text()
    for key, var in (("prometheus", "PROMETHEUS_VERSION"), ("alertmanager", "ALERTMANAGER_VERSION"), ("blackbox", "BLACKBOX_VERSION")):
        m = re.search(rf'{var}="([^"]+)"', tools)
        check(f"images.py {key} matches tests/install_upstream_tools.sh", bool(m) and IMAGES[key].endswith(":v" + m.group(1)))
    if shutil.which("docker"):
        (pathlib.Path(td) / ".env").write_text("ALERT_RELAY_WEBHOOK_TOKEN=t\n")
        shutil.copy(ref, pathlib.Path(td) / "docker-compose.yml")
        proc = subprocess.run(["docker", "compose", "--env-file", ".env", "--profile", "json", "config", "--quiet"], capture_output=True, text=True, cwd=td)
        check("e2e compose passes `docker compose config` next to a built stack", proc.returncode == 0, proc.stderr[:400])


def section_validation() -> None:
    print("\n[2] model validation")
    base = raw_of(DEMO)

    def errs(mut) -> list[str]:
        raw = copy.deepcopy(base)
        mut(raw)
        return load_hub(raw, DEMO.parent).errors

    def warns(mut) -> list[str]:
        raw = copy.deepcopy(base)
        mut(raw)
        return load_hub(raw, DEMO.parent).warnings

    check("unknown channel", any("unknown channel" in e for e in errs(lambda r: r["hub"]["routes"]["p1_ops"][0].update(channel="carrier-pigeon"))))
    check("literal secret in a route is rejected", any("${VAR}" in e for e in errs(lambda r: r["hub"]["routes"]["p1_ops"][0].update(webhook="https://open.feishu.cn/x"))))
    check("tier route must exist", any("not defined" in e for e in errs(lambda r: r["hub"]["tiers"]["P1"].update(route="nope"))))
    check("unknown mention", any("mention" in e for e in errs(lambda r: r["hub"]["tiers"]["P0"].update(mention=["ghost"]))))
    check("unknown provider", any("no provider module" in e for e in errs(lambda r: r["resources"].update(x={"provider": "made-up"}))))
    check("native resource needs no module", not errs(lambda r: r["resources"].update(x={"provider": "made-up", "delivery": "native"})))
    check("unknown signal override", any("unknown signal" in e for e in errs(lambda r: r["resources"]["supabase-demo"].update(pull={"cpu": {"P1": 1}}))))
    check("bad push kind", any("has no" in e for e in errs(lambda r: r["resources"]["sentry-demo"].update(push=["email"]))))
    check("unknown target", any("unknown target" in e for e in errs(lambda r: r["hub"].update(target="k8s"))))
    check("grafana-cloud needs public_url", any("public_url" in e for e in errs(lambda r: r["hub"].update(target="grafana-cloud"))))
    check("imap needs host/user/password refs", any("hub.imap.host" in e for e in errs(lambda r: r["hub"].update(email_ingest=["imap"]))))
    w = warns(lambda r: r["resources"].update(db={"provider": "supabase", "project_ref": "abcdefghijklmnopqrst", "push": ["email"]}))
    check("supabase without secret key: pull off, email only (warning)", any("pulling metrics is off" in x for x in w), str(w))
    hub = load_hub(copy.deepcopy(base) | {"resources": {"db": {"provider": "supabase", "project_ref": "abcdefghijklmnopqrst", "push": ["email"]}}}, DEMO.parent)
    check("... and builds no scrape job for it", not hub.pull_resources() and hub.resources[0].push == ["email"])


def section_metric_sources() -> None:
    print("\n[3] metric source conformance (every provider module)")
    mods = load_modules()
    for name, m in sorted(mods.items()):
        pull = m.get("pull") or {}
        if not pull:
            continue
        check(f"{name}: pull.kind is prometheus | json_exporter | blackbox", pull.get("kind") in ("prometheus", "json_exporter", "blackbox"))
        demo_capable = pull.get("kind") in ("prometheus", "json_exporter") and not pull.get("from_resource")
        for sname, sig in (pull.get("signals") or {}).items():
            ok = sig.get("alertname") and sig.get("expr") and sig.get("levels") and set(sig["levels"]) <= {"P0", "P1", "P2"} and sig.get("direction", "above") in ("above", "below")
            check(f"{name}.{sname}: alertname / expr / levels / direction", bool(ok))
            check(f"{name}.{sname}: expr selects by %(sel)s", "%(sel)s" in str(sig.get("expr")))
            samples = m.get("demo_samples") or {}
            if not demo_capable:
                continue
            check(f"{name}.{sname}: has demo samples (fixtures)", bool(samples))
            metric_names = set(re.findall(r"([a-zA-Z_:][a-zA-Z0-9_:]*)\{", str(sig["expr"]))) - {"by"}
            for lvl, text in samples.items():
                have = set(re.findall(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)", str(text), re.M))
                missing = metric_names - have
                if lvl == "normal" or lvl in sig["levels"]:
                    check(f"{name}.{sname}: sample {lvl} exposes {sorted(metric_names)}", not missing, str(missing))
        for t in pull.get("targets") or []:
            check(f"{name}: json_exporter target {t.get('module')} has url + metrics with JSONPath", bool(t.get("url") and all(x.get("path", "").startswith("{") for x in t.get("metrics") or [])))
        for key, spec in (m.get("credentials") or {}).items():
            check(f"{name}: credential {key} says what it is needed for", (spec or {}).get("required_for") in ("pull", "verify"))


def section_event_sources() -> None:
    print("\n[4] event source conformance (team mapping files in examples/)")
    for p in sorted(glob.glob(str(REPO_ROOT / "examples" / "notification-hub" / "mappings" / "*.yml"))):
        m = yaml.safe_load(open(p, encoding="utf-8"))
        name = pathlib.Path(p).name
        check(f"{name}: validates", ingest.validate_mapping(m) == [], str(ingest.validate_mapping(m)))
        for ex in m.get("examples") or []:
            doc = ex.get("body") if m["kind"] == "webhook" else ex.get("email")
            hit = ingest.match_mapping([m], m["kind"], str(m.get("name") or ""), doc, ex.get("headers") or {})
            alert = ingest.build_alert(m, doc, {"projects.by_alias": {"ledger": "ledger"}}, now=1.8e9) if hit else None
            want = (ex.get("expect") or {}).get("labels") or {}
            check(f"{name}: {ex['name']}", bool(alert) and all(alert["labels"].get(k) == str(v) for k, v in want.items()), json.dumps(alert))


def section_email_sources() -> None:
    print("\n[5] email source conformance (HTTP JSON, raw RFC 822, IMAP, Cloudflare Worker)")
    import app as relay_app

    raw = (b"From: Supabase <noreply@supabase.com>\r\nSubject: Project abcdefghijklmnopqrst is running out of disk space\r\n"
           b"Date: Thu, 24 Dec 2026 07:12:00 +0000\r\nAuthentication-Results: mx.cloudflare.net; dkim=pass\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nDisk 86%.\r\n")
    doc = ingest.parse_raw_email(raw)
    check("raw RFC 822 -> unified body", doc["from"].endswith("<noreply@supabase.com>") and "disk" in doc["subject"] and doc["received_at"] == "2026-12-24T07:12:00Z"
          and "Disk 86%" in doc["text"] and "dkim=pass" in doc["auth"], json.dumps(doc))
    mp = ("--b\r\nContent-Type: text/html\r\n\r\n<p>html <b>part</b></p>\r\n--b\r\nContent-Type: text/plain\r\n\r\nplain part\r\n--b--\r\n")
    doc2 = ingest.parse_raw_email(b"From: a@b.c\r\nSubject: s\r\nMIME-Version: 1.0\r\nContent-Type: multipart/alternative; boundary=b\r\n\r\n" + mp.encode())
    check("multipart prefers text/plain", doc2["text"].strip() == "plain part", doc2["text"])
    body = ingest.normalize_email_body({"from": "x@y.z", "subject": "s", "text": "t" * 30000, "received_at": "2026-12-24T00:00:00Z", "extra": 1})
    check("JSON body normalized to the contract keys", set(body) == {"from", "subject", "text", "received_at", "auth"} and len(body["text"]) == ingest.EMAIL_TEXT_MAX)

    # IMAP: fake server object injected into the relay
    am = Mock({"/api/v2/alerts": (200, "{}")})
    hub, files = build_files(raw_of(TEAM), TEAM.parent)
    cfg = json.loads(files["relay/config.json"])
    cfg["ingest"]["alertmanager_url"] = am.url
    cfg["ingest"]["imap"] = {"enabled": True, "host_env": "T_IMAP_HOST", "user_env": "T_IMAP_USER", "password_env": "T_IMAP_PASS", "folder": "Alerts"}
    os.environ.update({"T_IMAP_HOST": "imap.example.com", "T_IMAP_USER": "u", "T_IMAP_PASS": "p"})
    calls: list = []

    class FakeIMAP:
        def __init__(self, host, port):
            calls.append(("connect", host, port))

        def login(self, u, p):
            calls.append(("login", u))

        def select(self, folder):
            calls.append(("select", folder))

        def search(self, charset, crit):
            return "OK", [b"1 2"]

        def fetch(self, num, what):
            return "OK", [(b"1 (RFC822)", raw if num == b"1" else b"From: someone@else.com\r\nSubject: hi\r\n\r\nx")]

        def logout(self):
            calls.append(("logout",))

    relay_app.IMAP_FACTORY = FakeIMAP
    results = relay_app.poll_imap_once(cfg)
    posted = [json.loads(r["body"]) for r in am.requests if r["path"] == "/api/v2/alerts"]
    check("IMAP: logs in, selects the folder, logs out", ("select", "Alerts") in calls and ("logout",) in calls, str(calls))
    check("IMAP: matching email -> Alertmanager, other email ignored", [c for c, _ in results] == [200, 202] and posted and posted[0][0]["labels"]["resource"] == "supabase-main",
          str(results))

    node = shutil.which("node")
    if not node:
        print("  [SKIP] node not found: Cloudflare Worker test (CI runs it)")
        return
    td = pathlib.Path(tempfile.mkdtemp())
    (td / "worker.mjs").write_text(files["email-worker/worker.js"], encoding="utf-8")
    harness = r"""
import worker from "./worker.mjs";
const raw = new TextEncoder().encode("From: a@b.c\r\nSubject: disk\r\n\r\nbody");
const out = {};
async function run(status, backup) {
  const calls = { fetch: [], forward: [], reject: [] };
  globalThis.fetch = async (url, init) => { calls.fetch.push({ url, init: { ...init, body: new TextDecoder().decode(init.body) } }); if (status === 0) throw new Error("down"); return new Response("{}", { status }); };
  const message = { raw: new Blob([raw]).stream(), forward: async (to) => calls.forward.push(to), setReject: (r) => calls.reject.push(r) };
  await worker.email(message, { HUB_URL: "https://hub.example.com/", HUB_TOKEN: "tok", BACKUP_EMAIL: backup }, {});
  return calls;
}
out.ok = await run(200, undefined);
out.down = await run(0, undefined);
out.backup = await run(502, "ops@example.com");
console.log(JSON.stringify(out));
"""
    (td / "h.mjs").write_text(harness, encoding="utf-8")
    proc = subprocess.run([node, str(td / "h.mjs")], capture_output=True, text=True, cwd=td)
    if proc.returncode != 0:
        check("Cloudflare Worker runs under node", False, proc.stderr[:500])
        return
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    f = out["ok"]["fetch"][0]
    check("Worker POSTs raw RFC 822 to /ingest/email with the bearer token", f["url"] == "https://hub.example.com/ingest/email"
          and f["init"]["headers"]["Content-Type"] == "message/rfc822" and f["init"]["headers"]["Authorization"] == "Bearer tok" and "Subject: disk" in f["init"]["body"])
    check("Worker: hub up -> no reject, no forward", not out["ok"]["reject"] and not out["ok"]["forward"])
    check("Worker: hub down and no backup -> rejects (sender retries)", bool(out["down"]["reject"]))
    check("Worker: BACKUP_EMAIL always gets a copy", out["backup"]["forward"] == ["ops@example.com"] and not out["backup"]["reject"])


def section_engine() -> None:
    print("\n[6] alert engine contract (Alertmanager API v2): ingest shape, drill, silence")
    m = yaml.safe_load(open(REPO_ROOT / "keel_stack/hub/mappings/sentry.webhook.yml"))
    alert = ingest.build_alert(m, m["examples"][0]["body"], now=1.8e9)
    check("ingested alert has the API v2 postableAlert shape", set(alert) <= {"labels", "annotations", "startsAt", "endsAt", "generatorURL"}
          and all(isinstance(v, str) for v in alert["labels"].values()) and re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", alert["endsAt"]))
    silences: list = []
    alerts: list = []
    metrics_calls = {"n": 0}

    def am_alerts(h, body):
        alerts.extend(json.loads(body))
        return 200, "{}"

    def am_silences(h, body):
        if h.command == "POST":
            silences.append(json.loads(body))
            return 200, '{"silenceID": "abc-123"}'
        return 200, json.dumps([{"id": "abc-123", "status": {"state": "active"}, "endsAt": "x", "matchers": [{"name": "alertname", "value": "A", "isRegex": False}], "comment": "c", "createdBy": "me"}])

    def relay_metrics(h, body):
        metrics_calls["n"] += 1
        n = metrics_calls["n"]
        return 200, (f'keel_alert_relay_deliveries_total{{route="p0_prod",severity="P0",status="delivered"}} {n}\n'
                     f'keel_alert_relay_deliveries_total{{route="p1_ops",severity="P1",status="delivered"}} {n}\n')

    mock = Mock({"/api/v2/alerts": am_alerts, "/api/v2/silences": am_silences, "/api/v2/silence/": (200, "{}"), "/metrics": relay_metrics,
                 "/digest/flush": (200, '{"delivered": true}'), "/digest": lambda h, body: (200, json.dumps({"firing": [{"labels": a["labels"]} for a in alerts]}))})
    td = tempfile.mkdtemp()
    shutil.copy(DEMO, pathlib.Path(td) / "stack.yml")
    ns = types.SimpleNamespace(config=str(pathlib.Path(td) / "stack.yml"), alertmanager_url=mock.url, prometheus_url=mock.url, relay_url=mock.url,
                               yes=True, severity="P0,P1,P2", flush_digest=True, keep=False, timeout=5.0)
    code = cli_hub.hub_verify(ns)
    drills = [a for a in alerts if a["labels"].get("alertname") == "KeelStackDrill"]
    check("verify --yes: one drill alert per severity, then resolved", code == 0 and sorted({a["labels"]["severity"] for a in drills}) == ["P0", "P1", "P2"] and len(drills) == 6,
          f"code={code} {len(drills)}")
    ns.yes = False
    before = len(alerts)
    check("verify without --yes sends nothing", cli_hub.hub_verify(ns) == 0 and len(alerts) == before)
    sa = types.SimpleNamespace(config=ns.config, alertmanager_url=mock.url, prometheus_url=None, relay_url=None, action="add",
                               matchers=["alertname=SupabaseDiskUsageHigh", "resource=~supabase-.*"], duration="2h", comment="migrating", author="ops")
    check("silence add -> POST /api/v2/silences with matchers", cli_hub.cmd_silence(sa) == 0 and silences and silences[0]["matchers"][1]["isRegex"] is True)
    sa.action, sa.matchers = "list", []
    check("silence list", cli_hub.cmd_silence(sa) == 0)
    sa.action, sa.id = "expire", "abc-123"
    check("silence expire -> DELETE /api/v2/silence/<id>", cli_hub.cmd_silence(sa) == 0 and any(r["method"] == "DELETE" for r in mock.requests))
    dr = types.SimpleNamespace(config=ns.config, alertmanager_url=mock.url, prometheus_url=mock.url, relay_url=mock.url, offline=True, json=True, fail_on=None)
    check("doctor --offline runs", cli_hub.hub_doctor(dr) == 0)


def section_targets() -> None:
    print("\n[7] deploy target conformance (self-hosted, grafana-cloud)")
    raw = raw_of(TEAM)
    outs = {}
    for name in sorted(TARGETS):
        r = copy.deepcopy(raw)
        r["hub"]["target"] = name
        hub, files = build_files(r, TEAM.parent)
        check(f"{name}: builds", not hub.errors, str(hub.errors))
        outs[name] = files
        check(f"{name}: renders configs only (no Compose, no relay sources)", not any("compose" in f or f.startswith("alert-relay-src/") for f in files))
        check(f"{name}: RUNNING.md names the pinned images", "keel-stack-relay:" in files["RUNNING.md"])
    a, b = outs["self-hosted"], outs["grafana-cloud"]
    check("targets share the same rules", a["prometheus/rules/hub.rules.yml"] == b["prometheus/rules/hub.rules.yml"])
    ra, rb = json.loads(a["relay/config.json"]), json.loads(b["relay/config.json"])
    ra["ingest"].pop("alertmanager_url"), rb["ingest"].pop("alertmanager_url")
    check("targets share the same relay config (except where ingest posts)", ra == rb)
    ama, amb = yaml.safe_load(a["alertmanager/alertmanager.yml"]), yaml.safe_load(b["alertmanager/alertmanager.yml"])
    check("targets share Alertmanager routes and inhibition", ama["route"] == amb["route"] and ama["inhibit_rules"] == amb["inhibit_rules"])
    check("grafana-cloud: Alertmanager calls the public relay URL with a token placeholder", "https://hub.acme.dev/webhook/alertmanager" in b["alertmanager/alertmanager.yml"]
          and TOKEN_PLACEHOLDER in b["alertmanager/alertmanager.yml"])
    check("grafana-cloud: Alloy scrapes every job and remote_writes", "prometheus.remote_write" in b["alloy/config.alloy"] and b["alloy/config.alloy"].count("prometheus.scrape") >= 5)

    # grafana-cloud deploy against a mock Mimir
    mimir = Mock({"/api/prom/config/v1/rules/": (202, ""), "/api/v1/alerts": (201, "")})
    td = pathlib.Path(tempfile.mkdtemp())
    r = copy.deepcopy(raw)
    r["hub"]["target"] = "grafana-cloud"
    r["hub"]["mappings"] = [str(TEAM.parent / "mappings" / "acme-billing.webhook.yml")]
    (td / "stack.yml").write_text(yaml.safe_dump(r), encoding="utf-8")
    env = {"GRAFANA_CLOUD_PROM_URL": f"{mimir.url}/api/prom", "GRAFANA_CLOUD_PROM_USER": "123", "GRAFANA_CLOUD_AM_URL": mimir.url, "GRAFANA_CLOUD_AM_USER": "456",
           "GRAFANA_CLOUD_API_KEY": "glc_key", "ALERT_RELAY_WEBHOOK_TOKEN": "relay-secret"}
    old = {k: os.environ.get(k) for k in env}
    try:
        cli_hub.cmd_build(types.SimpleNamespace(config=str(td / "stack.yml"), out=None, check=False))
        code_dry = cli_hub.cmd_deploy(types.SimpleNamespace(config=str(td / "stack.yml"), yes=False))
        check("grafana-cloud deploy dry-run without credentials: exit 0, nothing sent", code_dry == 0 and not mimir.requests)
        os.environ.update(env)
        code = cli_hub.cmd_deploy(types.SimpleNamespace(config=str(td / "stack.yml"), yes=True))
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    rules_posts = [x for x in mimir.requests if "/config/v1/rules/keel-stack-hub" in x["path"]]
    am_posts = [x for x in mimir.requests if x["path"] == "/api/v1/alerts"]
    check("grafana-cloud deploy: uploads every rule group", code == 0 and len(rules_posts) == len(yaml.safe_load(b["prometheus/rules/hub.rules.yml"])["groups"]), f"code={code}")
    check("grafana-cloud deploy: basic auth with the stack user", rules_posts and rules_posts[0]["headers"].get("Authorization", "").startswith("Basic "))
    uploaded = yaml.safe_load(am_posts[0]["body"]) if am_posts else {}
    check("grafana-cloud deploy: Alertmanager config uploaded with the relay token injected", "relay-secret" in str(uploaded.get("alertmanager_config")))
    check("... but the rendered file still holds only the placeholder", "relay-secret" not in (td / "generated/hub/alertmanager/alertmanager.yml").read_text())


def section_no_vendor_branches() -> None:
    print("\n[8] core code has no provider / channel branches (only the registries name them)")
    from keel_stack import notify

    # "webhook" is also an input kind; "alertmanager" is a legacy channel alias and a component name
    names = (set(load_modules()) | set(notify.CHANNELS) | set(TARGETS)) - {"webhook", "alertmanager"}
    core = ["keel_stack/ingest.py", "keel_stack/hub/model.py", "keel_stack/hub/render.py", "keel_stack/hub/build.py", "keel_stack/hub/cli_hub.py"]
    for rel in core:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        code = "\n".join(l for l in text.splitlines() if not l.strip().startswith("#"))
        hits = [n for n in names if re.search(rf"(==|!=)\s*['\"]{re.escape(n)}['\"]|['\"]{re.escape(n)}['\"]\s*(==|!=)|\.get\(['\"]{re.escape(n)}['\"]\)", code)]
        check(f"{rel}: no comparisons against provider/channel/target names", not hits, str(hits))


def section_reload_and_consistency() -> None:
    print("\n[9] build --reload and doctor consistency checks (mock components)")
    import hashlib

    from keel_stack.hub.cli_hub import _norm_am, _route_in_tree, normalize_promql

    check("PromQL normalized: whitespace and matcher order", normalize_promql('x{b="2", a="1"} >= 0.8') == normalize_promql('x{a="1",b="2"}>=0.8'))
    check("PromQL normalization keeps commas inside quoted values", normalize_promql('x{a=~"p,q",b="1"}') == 'x{a=~"p,q",b="1"}')
    check("Alertmanager normalization: 24h == 1d, matcher order, continue:false",
          _norm_am({"matchers": ['b="1"', 'a="2"'], "repeat_interval": "24h", "continue": False}) == _norm_am({"repeat_interval": "1d", "matchers": ['a="2"', 'b="1"']}))
    check("route found nested under a parent route", _route_in_tree({"receiver": "x"}, {"receiver": "root", "routes": [{"receiver": "p", "routes": [{"receiver": "x"}]}]}))
    td = pathlib.Path(tempfile.mkdtemp())
    raw = raw_of(DEMO)
    (td / "stack.yml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    (td / ".env").write_text("ALERT_RELAY_WEBHOOK_TOKEN=tok\nALERT_WEBHOOK_P0_PROD=http://x/p0\nALERT_WEBHOOK_P1_OPS=http://x/p1\nALERT_WEBHOOK_P2_DIGEST=http://x/p2\n")
    cli_hub.cmd_build(types.SimpleNamespace(config=str(td / "stack.yml"), out=None, check=False, reload=False, alertmanager_url=None, prometheus_url=None, relay_url=None))
    out = td / "generated" / "hub"
    rules = yaml.safe_load((out / "prometheus/rules/hub.rules.yml").read_text())
    am_cfg = yaml.safe_load((out / "alertmanager/alertmanager.yml").read_text())
    prom_cfg = yaml.safe_load((out / "prometheus/prometheus.yml").read_text())
    sha = hashlib.sha256((out / "relay/config.json").read_bytes()).hexdigest()
    loaded_rules = {"status": "success", "data": {"groups": [{"name": g["name"], "rules": [{"type": "alerting", "name": r["alert"], "query": r["expr"].replace(" ", "")} for r in g["rules"]]} for g in rules["groups"]]}}
    am_status = {"config": {"original": yaml.safe_dump({**am_cfg, "route": {"receiver": "default", "routes": [{"matchers": ['team="x"'], "receiver": "other"}, am_cfg["route"]]}})}}
    state = {"reloads": []}

    def reload_ok(h, body):
        state["reloads"].append(h.path)
        return 200, "{}"

    mock = Mock({"/api/v1/rules": (200, json.dumps(loaded_rules)), "/api/v1/status/config": (200, json.dumps({"data": {"yaml": yaml.safe_dump(prom_cfg)}})),
                 "/api/v1/targets": (200, json.dumps({"data": {"activeTargets": []}})), "/api/v2/status": (200, json.dumps(am_status)), "/-/ready": (200, "ok"),
                 "/healthz": (200, json.dumps({"status": "ok", "config_sha256": sha})), "/metrics": (200, ""), "/-/reload": reload_ok})
    ns = types.SimpleNamespace(config=str(td / "stack.yml"), alertmanager_url=mock.url, prometheus_url=mock.url, relay_url=mock.url, offline=False, json=True, fail_on="missing")
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_hub.hub_doctor(ns)
    rep = json.loads(buf.getvalue())
    cons = {c["component"]: c["ok"] for c in rep.get("consistency") or []}
    check("doctor: rules loaded, scrape jobs, merged Alertmanager (nested) and relay sha all match", cons == {"prometheus": True, "prometheus scrape": True, "alertmanager": True, "alert-relay": True} and code == 0, json.dumps(rep.get("problems")))
    (out / "relay/config.json").write_text("{}")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli_hub.hub_doctor(ns)
    rep = json.loads(buf.getvalue())
    check("doctor: a stale relay config is reported and --fail-on missing exits 1", code == 1 and any(c["component"] == "alert-relay" and c["ok"] is False for c in rep["consistency"]))
    bns = types.SimpleNamespace(config=str(td / "stack.yml"), out=None, check=False, reload=True, alertmanager_url=mock.url, prometheus_url=mock.url, relay_url=mock.url)
    code = cli_hub.cmd_build(bns)
    check("build --reload POSTs /-/reload to Prometheus, Alertmanager and alert-relay", code == 0 and state["reloads"].count("/-/reload") == 3, str(state))
    state["reloads"].clear()
    bns.reload = False
    cli_hub.cmd_build(bns)
    check("build without --reload never calls /-/reload (opt-in)", not state["reloads"])


def main() -> int:
    section_reload_and_consistency()
    section_no_vendor_branches()
    section_build()
    section_validation()
    section_metric_sources()
    section_event_sources()
    section_email_sources()
    section_engine()
    section_targets()
    print(f"\nHub summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
