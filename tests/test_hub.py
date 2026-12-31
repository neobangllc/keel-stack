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
    check("team: notify.P0 lists two webhooks (channel detected by the relay), the first with a mention and a signing secret",
          relay["notify"]["P0"] == [{"channel": "auto", "webhook_env": "ALERT_WEBHOOK_P0", "sign_secret_env": "FEISHU_SIGN_SECRET_P0", "mention": ["ou_0123456789abcdef"]},
                                    {"channel": "auto", "webhook_env": "TELEGRAM_WEBHOOK_P0"}], json.dumps(relay["notify"]))
    check("team: relay config has no route names any more", "routes" not in relay and "severity_routes" not in relay)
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
    shutil.copy(DEMO.parent / ".env.example", pathlib.Path(td) / ".env.example")
    cfg = str(pathlib.Path(td) / "stack.yml")
    ns = types.SimpleNamespace(config=cfg, out=None, check=False)
    check("cli build writes generated/hub", cli_hub.cmd_build(ns) == 0 and (pathlib.Path(td) / "generated/hub/relay/config.json").is_file())
    ns.check = True
    check("cli build --check: up to date", cli_hub.cmd_build(ns) == 0)
    (pathlib.Path(td) / "generated/hub/relay/config.json").write_text("{}")
    check("cli build --check: drift -> 1", cli_hub.cmd_build(ns) == 1)
    ns.check = False
    cli_hub.cmd_build(ns)
    running = (pathlib.Path(td) / "generated/hub/RUNNING.md").read_text()
    for needle in ("/-/reload", "/api/v2/alerts", "amtool", "/digest/flush", "Wiring checklist"):
        check(f"RUNNING.md gives the manual equivalent: {needle}", needle in running)
    raw = raw_of(DEMO)
    raw["hub"]["target"] = "compose"
    h = load_hub(raw, DEMO.parent)
    check("hub.target: compose -> self-hosted with a migration warning", h.target == "self-hosted" and any("docs/notification-hub-run.md" in w for w in h.warnings))
    raw = raw_of(DEMO)
    raw["hub"]["endpoints"] = {"alertmanager": "am.internal:9093", "relay": "relay.internal:9095"}
    raw["hub"]["secrets_dir"] = "/etc/hub-secrets"
    _, f2 = build_files(raw, DEMO.parent)
    check("hub.endpoints / secrets_dir flow into the generated configs", "am.internal:9093" in f2["prometheus/prometheus.yml"] and "relay.internal:9095" in f2["alertmanager/alertmanager.yml"]
          and "/etc/hub-secrets/relay_ingest_token" in f2["alertmanager/alertmanager.yml"]
          and "/etc/hub-secrets/relay_admin_token" in f2["prometheus/prometheus.yml"] and json.loads(f2["relay/config.json"])["ingest"]["alertmanager_url"] == "http://am.internal:9093")

    # test-only Compose (tests/e2e, used by the hub-e2e CI job): guardrails, pinned images, works with the build output
    from keel_stack.hub.images import IMAGES

    ref = REPO_ROOT / "tests" / "e2e" / "docker-compose.yml"
    compose = yaml.safe_load(ref.read_text(encoding="utf-8"))
    for name, svc in compose["services"].items():
        ok = svc.get("restart") == "unless-stopped" and svc.get("mem_limit") and svc.get("healthcheck") and (svc.get("logging") or {}).get("options", {}).get("max-file") == "3"
        check(f"e2e compose: {name} has restart / mem_limit / logging / healthcheck", bool(ok))
    ref_images = {re.sub(r"^\$\{KEEL_STACK_[A-Z]+_IMAGE:-", "", svc["image"]).rstrip("}") for svc in compose["services"].values()}
    want = {v for k, v in IMAGES.items() if k != "alloy"}
    check("e2e compose pins exactly the images in keel_stack/hub/images.py", ref_images == want, f"{sorted(ref_images)} vs {sorted(want)}")
    tools = (REPO_ROOT / "tests" / "install_upstream_tools.sh").read_text()
    for key, var in (("prometheus", "PROMETHEUS_VERSION"), ("alertmanager", "ALERTMANAGER_VERSION"), ("blackbox", "BLACKBOX_VERSION")):
        m = re.search(rf'{var}="([^"]+)"', tools)
        check(f"images.py {key} matches tests/install_upstream_tools.sh", bool(m) and IMAGES[key].endswith(":v" + m.group(1)))
    if shutil.which("docker"):
        (pathlib.Path(td) / ".env").write_text("ALERT_RELAY_INGEST_TOKEN=t\nALERT_RELAY_ADMIN_TOKEN=a\nKEEL_PROBER_TOKEN=p\n")
        shutil.copy(ref, pathlib.Path(td) / "docker-compose.yml")
        proc = subprocess.run(["docker", "compose", "--env-file", ".env", "--profile", "json", "--profile", "probes", "config", "--quiet"], capture_output=True, text=True, cwd=td)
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

    check("unknown channel", any("unknown channel" in e for e in errs(lambda r: r["notify"].update(P1=[{"url": "${A}", "channel": "carrier-pigeon"}]))))
    check("literal webhook is rejected", any("${VAR}" in e for e in errs(lambda r: r["notify"].update(P1=["https://open.feishu.cn/x"]))))
    check("every level needs a webhook", any("notify.P2" in e for e in errs(lambda r: r["notify"].pop("P2"))))
    check("unknown level", any("unknown level" in e for e in errs(lambda r: r["notify"].update(P3=["${A}"]))))
    check("an entry without url needs a named channel", any("needs url" in e for e in errs(lambda r: r["notify"].update(P1=[{"at": ["x"]}]))))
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
    # github: webhook secret required, repos map to projects
    check("github resource without webhook_secret is rejected", any("credentials.webhook_secret: required" in e for e in errs(lambda r: r["resources"]["github-demo"].pop("credentials"))))
    check("github webhook_secret must be a ${VAR}", any("${VAR}" in e for e in errs(lambda r: r["resources"]["github-demo"].update(credentials={"webhook_secret": "plain"}))))
    check("a repo under two projects is rejected", any("more than one project" in e for e in errs(lambda r: r["projects"].update(other={"tier": "standard", "repos": ["demo-org/demo-app"]}))))
    hub = load_hub(copy.deepcopy(base), DEMO.parent)
    lk = hub.lookups()
    check("projects.repos -> projects.by_alias, tiers -> projects.tier", lk["projects.by_alias"].get("demo-org/demo-app") == "demo-app" and lk["projects.tier"].get("demo-app") == "standard", str(lk))
    gh = next(m for m in hub.mappings if m.get("name") == "github")
    check("github mapping verifies with the resource's secret variable", gh["verify"]["hmac_sha256"]["secret_env"] == "GITHUB_WEBHOOK_SECRET" and "examples" not in gh)
    raw = copy.deepcopy(base)
    raw["resources"]["github-demo"]["credentials"] = {"webhook_secret": "${GH_HOOK_SECRET_DEMO}"}
    gh = next(m for m in load_hub(raw, DEMO.parent).mappings if m.get("name") == "github")
    check("a renamed secret variable flows into the relay mapping", gh["verify"]["hmac_sha256"]["secret_env"] == "GH_HOOK_SECRET_DEMO")
    _, f3 = build_files(raw_of(DEMO), DEMO.parent)
    run = f3["RUNNING.md"]
    check("RUNNING.md: GitHub webhook steps (URL, application/json, secret, Workflow runs only)",
          "/ingest/github (no token" in run and "?token=" not in run and "application/json" in run and "X-Hub-Signature-256" in run and '"Workflow runs"' in run and "`GITHUB_WEBHOOK_SECRET`" in run, run[-1500:])


def section_security() -> None:
    print("\n[2b] v0.10.0 security: tokens, signature secrets, escalation per severity, scrape auth, time zone")
    hub, files = build_files(raw_of(TEAM), TEAM.parent)
    env = files[".env.example"]
    check("both relay tokens are in .env.example; the old shared token is gone",
          "ALERT_RELAY_INGEST_TOKEN=" in env and "ALERT_RELAY_ADMIN_TOKEN=" in env and "ALERT_RELAY_WEBHOOK_TOKEN" not in "".join(files.values()))
    prom = yaml.safe_load(files["prometheus/prometheus.yml"])
    relay_job = next(j for j in prom["scrape_configs"] if j["job_name"] == "hub/alert-relay")
    check("Prometheus scrapes alert-relay /metrics with the admin token file", relay_job.get("authorization", {}).get("credentials_file") == "/run/secrets/relay_admin_token", str(relay_job))
    am = yaml.safe_load(files["alertmanager/alertmanager.yml"])
    creds = {json.dumps(r["webhook_configs"][0]["http_config"]) for r in am["receivers"]}
    check("Alertmanager calls the relay with the ingest token file", creds == {json.dumps({"authorization": {"type": "Bearer", "credentials_file": "/run/secrets/relay_ingest_token"}})}, str(creds))
    run = files["RUNNING.md"]
    check("RUNNING.md: heartbeats use the Authorization header, admin calls the admin token",
          "/heartbeat/" in run and "Authorization: Bearer $ALERT_RELAY_INGEST_TOKEN" in run and "Bearer $ALERT_RELAY_ADMIN_TOKEN" in run and "?token=" not in run, run[-2000:])
    check("RUNNING.md: signature secrets must be non-empty", "Signature secrets must be non-empty" in run and "`SENTRY_CLIENT_SECRET`" in run)
    relay = json.loads(files["relay/config.json"])
    check("relay config carries hub.timezone (times on cards)", relay.get("timezone") == "Asia/Shanghai", str(relay.get("timezone")))
    check("relay config has no dead-man interval (pinged only on Watchdog)", relay["deadman"] == {"heartbeat_url": ""}, str(relay["deadman"]))
    # paging: listed under P0 only, so only P0 alerts reach it (no shared routes any more)
    raw = raw_of(TEAM)
    raw["notify"]["P0"].append({"channel": "pagerduty", "routing_key": "${PAGERDUTY_ROUTING_KEY}"})
    raw["notify"]["P1"] = list(raw["notify"]["P0"][:1]) + raw["notify"]["P1"]   # P1 shares P0's Feishu webhook
    hub2 = load_hub(raw, TEAM.parent)
    import app as relay_app

    cfg = {"notify": hub2.notify}
    check("relay: a P1 sharing P0's webhook never reaches P0's paging channel",
          "pagerduty" not in [c["channel"] for c in relay_app.level_channels(cfg, "P1")]
          and "pagerduty" in [c["channel"] for c in relay_app.level_channels(cfg, "P0")], json.dumps(hub2.notify))
    # a mapping that verifies signatures needs its secret listed (validate) and set (relay)
    td = pathlib.Path(tempfile.mkdtemp())
    shutil.copy(TEAM, td / "stack.yml")
    shutil.copytree(TEAM.parent / "mappings", td / "mappings")
    shutil.copytree(TEAM.parent / "checks", td / "checks")
    (td / ".env.example").write_text("".join(l + "\n" for l in (TEAM.parent / ".env.example").read_text().splitlines() if not l.startswith("STRIPE_WEBHOOK_SECRET")))
    from keel_stack.validate import validate_file

    rep = validate_file(td / "stack.yml")
    check("validate: a signature secret missing from .env.example is an error that says why",
          any("stripe.webhook verifies signatures with STRIPE_WEBHOOK_SECRET" in e and "rejects every event" in e for e in rep["errors"]), str(rep["errors"]))
    (td / "mappings" / "q.webhook.yml").write_text(yaml.safe_dump({"provider": "legacy-cron", "kind": "webhook", "name": "legacy-cron", "accept_query_token": True,
                                                                   "alert": {"alertname": "CronFailed", "severity": "P1"}}))
    raw = yaml.safe_load((td / "stack.yml").read_text())
    raw["hub"]["mappings"] = raw["hub"]["mappings"] + ["mappings/q.webhook.yml"]
    (td / "stack.yml").write_text(yaml.safe_dump(raw))
    shutil.copy(TEAM.parent / ".env.example", td / ".env.example")
    rep = validate_file(td / "stack.yml")
    check("validate: accept_query_token is allowed but warned about", not rep["errors"] and any("accept_query_token" in w for w in rep["warnings"]), json.dumps(rep))
    bad = {"provider": "x", "kind": "webhook", "name": "x", "accept_query_token": True, "verify": {"hmac_sha256": {"header": "X-Sig", "secret_env": "S"}}, "alert": {"severity": "P1"}}
    check("mapping: accept_query_token together with verify is rejected", any("accept_query_token is only" in e for e in ingest.validate_mapping(bad)))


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
            expect = ex.get("expect") or {}
            if expect.get("matched") is False:
                check(f"{name}: {ex['name']} (not matched)", hit is None)
                continue
            alert = ingest.build_alert(m, doc, ex.get("lookups") or {"projects.by_alias": {"ledger": "ledger"}}, now=1.8e9) if hit else None
            want = expect.get("labels") or {}
            resolved = bool(alert) and alert["endsAt"] == ingest._iso(1.8e9)
            check(f"{name}: {ex['name']}", bool(alert) and all(alert["labels"].get(k) == str(v) for k, v in want.items())
                  and (expect.get("status") is None or resolved == (expect["status"] == "resolved")), json.dumps(alert))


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
    print("\n[6] alert engine contract (Alertmanager API v2): ingest shape")
    m = yaml.safe_load(open(REPO_ROOT / "keel_stack/hub/mappings/sentry.webhook.yml"))
    alert = ingest.build_alert(m, m["examples"][0]["body"], now=1.8e9)
    check("ingested alert has the API v2 postableAlert shape", set(alert) <= {"labels", "annotations", "startsAt", "endsAt", "generatorURL"}
          and all(isinstance(v, str) for v in alert["labels"].values()) and re.match(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$", alert["endsAt"]))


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

    check("grafana-cloud: RUNNING.md explains the mimirtool upload and the token placeholder", "mimirtool rules load" in b["RUNNING.md"] and TOKEN_PLACEHOLDER in b["RUNNING.md"])


def section_no_vendor_branches() -> None:
    print("\n[8] core code has no provider / channel branches (only the registries name them)")
    from keel_stack import notify

    # "webhook" is also an input kind; "alertmanager" is a legacy channel alias and a component name
    names = (set(load_modules()) | set(notify.CHANNELS) | set(TARGETS)) - {"webhook", "alertmanager"}
    core = ["keel_stack/ingest.py", "keel_stack/hub/model.py", "keel_stack/hub/render.py", "keel_stack/hub/build.py", "keel_stack/hub/cli_hub.py",
            "keel_stack/validate.py", "keel_stack/init.py"]
    for rel in core:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        code = "\n".join(l for l in text.splitlines() if not l.strip().startswith("#"))
        hits = [n for n in names if re.search(rf"(==|!=)\s*['\"]{re.escape(n)}['\"]|['\"]{re.escape(n)}['\"]\s*(==|!=)|\.get\(['\"]{re.escape(n)}['\"]\)", code)]
        check(f"{rel}: no comparisons against provider/channel/target names", not hits, str(hits))


def main() -> int:
    section_no_vendor_branches()
    section_build()
    section_validation()
    section_security()
    section_metric_sources()
    section_event_sources()
    section_email_sources()
    section_engine()
    section_targets()
    print(f"\nHub summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
