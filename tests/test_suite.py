#!/usr/bin/env python3
"""Comprehensive automated test suite for keel-stack."""
from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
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
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "services" / "alert-relay"))

from keel_stack.config import (  # noqa: E402
    DEFAULT_CARDINALITY_DROP_ATTRS,
    DEFAULT_PII_REDACT_KEYS,
    load_raw_yaml,
    resolve_config,
    validate_against_schema,
    validate_semantics,
)
from keel_stack.renderers import render_all, sync_to_disk  # noqa: E402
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
        print(f"  [FAIL] {name}" + (f" :: {detail}" if detail else ""), file=sys.stderr)


def run_cli(args: list[str], cwd: pathlib.Path, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [CLI, *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
    )


def docker_compose_config_ok(compose_file: pathlib.Path, extra_files: list[pathlib.Path] | None = None) -> tuple[bool, str]:
    cmd = ["docker", "compose", "-f", str(compose_file)]
    for ef in extra_files or []:
        cmd.extend(["-f", str(ef)])
    cmd.extend(["config", "--quiet"])
    proc = subprocess.run(cmd, cwd=str(compose_file.parent.parent), capture_output=True, text=True)
    return proc.returncode == 0, (proc.stderr or proc.stdout).strip()


# Provider matrix shared with tests/upstream_validate.py.
PROVIDER_COMBOS: list[tuple[str, dict[str, Any]]] = [
    ("preset: minimal", {"version": 1, "name": "t-min", "presets": ["minimal"]}),
    ("preset: full-oss", {"version": 1, "name": "t-full", "presets": ["full-oss"]}),
    (
        "preset: full-oss + saas-pg-redis + secure-ingress",
        {
            "version": 1,
            "name": "t-prod",
            "presets": ["full-oss", "saas-pg-redis", "secure-ingress"],
            "ingress": {"provider": "caddy", "domain": "obs.test.local"},
        },
    ),
    ("preset: cloud-hybrid", {"version": 1, "name": "t-cloud", "presets": ["cloud-hybrid"]}),
    (
        "alt-oss: prometheus + jaeger + clickhouse + uptime-kuma + slack",
        {
            "version": 1,
            "name": "t-alt-oss",
            "presets": ["minimal"],
            "metrics": {"provider": "prometheus", "retention": "15d"},
            "traces": {"provider": "jaeger", "retention": "5d"},
            "logs": {"provider": "clickhouse", "retention": "10d"},
            "errors": {"provider": "sentry-external"},
            "probes": {"provider": "uptime-kuma"},
            "notify": {"provider": "slack"},
        },
    ),
    (
        "cloud-mix: aws-amp + honeycomb + aliyun-sls + pagerduty",
        {
            "version": 1,
            "name": "t-aws",
            "presets": ["cloud-hybrid"],
            "metrics": {"provider": "aws-amp", "aws_region": "ap-southeast-1"},
            "traces": {"provider": "honeycomb"},
            "logs": {"provider": "aliyun-sls", "aliyun_project": "p1", "aliyun_logstore": "l1"},
            "notify": {"provider": "pagerduty"},
        },
    ),
    (
        "cloud-mix: datadog all-in-one + webhook + extra_otel_exporters",
        {
            "version": 1,
            "name": "t-dd",
            "presets": ["cloud-hybrid"],
            "metrics": {"provider": "datadog"},
            "traces": {"provider": "datadog"},
            "logs": {"provider": "datadog"},
            "notify": {"provider": "webhook"},
            "extensions": {
                "extra_otel_exporters": {"debug/custom": {"verbosity": "basic"}},
                "extra_otel_pipelines": {"metrics": ["debug/custom"]},
            },
        },
    ),
    (
        "cloud-mix: grafana-cloud + alertmanager",
        {
            "version": 1,
            "name": "t-gcloud",
            "presets": ["cloud-hybrid"],
            "metrics": {"provider": "grafana-cloud"},
            "traces": {"provider": "grafana-cloud"},
            "logs": {"provider": "none"},
            "probes": {"provider": "none"},
            "notify": {"provider": "alertmanager"},
        },
    ),
]


# ---------------------------------------------------------------------------
# 1. JSON Schema validation (valid presets/examples + invalid rejections)
# ---------------------------------------------------------------------------
def test_schema_validation() -> None:
    print("\n[1/7] Schema validation tests")
    for cfg_path in [
        REPO_ROOT / "stack.yml",
        REPO_ROOT / "examples" / "minimal.stack.yml",
        REPO_ROOT / "examples" / "full-oss.stack.yml",
        REPO_ROOT / "examples" / "cloud-hybrid.stack.yml",
        REPO_ROOT / "examples" / "saas-pg-redis.stack.yml",
    ]:
        raw = load_raw_yaml(cfg_path)
        errs = validate_against_schema(raw)
        check(f"schema valid: {cfg_path.relative_to(REPO_ROOT)}", len(errs) == 0, "; ".join(errs))

    invalid_cases = [
        ("reject wrong version", {"version": 2}),
        ("reject unknown root key", {"version": 1, "unknown_key": True}),
        ("reject invalid preset", {"version": 1, "presets": ["not-a-preset"]}),
        ("reject invalid metrics provider", {"version": 1, "metrics": {"provider": "bogus"}}),
        ("reject invalid traces provider", {"version": 1, "traces": {"provider": "bogus"}}),
        ("reject invalid logs provider", {"version": 1, "logs": {"provider": "bogus"}}),
        ("reject invalid errors provider", {"version": 1, "errors": {"provider": "bogus"}}),
        ("reject invalid probes provider", {"version": 1, "probes": {"provider": "bogus"}}),
        ("reject invalid notify provider", {"version": 1, "notify": {"provider": "bogus"}}),
        ("reject invalid retention format", {"version": 1, "metrics": {"retention": "forever"}}),
        ("reject invalid mem_limit format", {"version": 1, "otel": {"mem_limit": "huge"}}),
    ]
    for label, payload in invalid_cases:
        errs = validate_against_schema(payload)
        check(f"schema {label}", len(errs) > 0, f"unexpectedly accepted: {payload}")


# ---------------------------------------------------------------------------
# 2. Multi-preset & all 6-slot provider rendering + real docker compose config
# ---------------------------------------------------------------------------
def test_multi_provider_rendering_and_compose() -> None:
    print("\n[2/7] Multi-provider rendering & real docker compose config tests")
    has_docker = shutil.which("docker") is not None
    check("docker CLI available for real compose config", has_docker)


    for label, cfg in PROVIDER_COMBOS:
        with tempfile.TemporaryDirectory(prefix="keel-stack-test-") as td:
            tdir = pathlib.Path(td)
            errs = validate_against_schema(cfg)
            check(f"[{label}] schema ok", len(errs) == 0, "; ".join(errs))
            eff = resolve_config(cfg)
            sem_errs, _ = validate_semantics(eff, tdir)
            check(f"[{label}] semantics ok", len(sem_errs) == 0, "; ".join(sem_errs))

            files, _ = render_all(eff, tdir)
            sync_to_disk(files, tdir / "generated", check_only=False)

            # Verify OTel pipeline guardrails
            otel = yaml.safe_load(files["otel/otel-collector.yaml"])
            pipes = otel["service"]["pipelines"]
            for pname, pcfg in pipes.items():
                check(
                    f"[{label}] otel {pname} starts with memory_limiter",
                    pcfg["processors"][0] == "memory_limiter",
                    str(pcfg["processors"]),
                )
            if "metrics" in pipes:
                check(
                    f"[{label}] otel metrics has cardinality_guard & service_label",
                    "attributes/cardinality_guard" in pipes["metrics"]["processors"]
                    and "transform/service_label" in pipes["metrics"]["processors"],
                )
                drop_keys = [a["key"] for a in otel["processors"]["attributes/cardinality_guard"]["actions"]]
                check(
                    f"[{label}] cardinality_guard drops all 7 high-cardinality attrs",
                    all(k in drop_keys for k in DEFAULT_CARDINALITY_DROP_ATTRS),
                )
            if "traces" in pipes:
                check(
                    f"[{label}] otel traces keeps high-card & scrubs PII + tail_sampling",
                    "attributes/cardinality_guard" not in pipes["traces"]["processors"]
                    and "transform/pii_scrub" in pipes["traces"]["processors"]
                    and "tail_sampling" in pipes["traces"]["processors"],
                )
            if "logs" in pipes:
                check(
                    f"[{label}] otel logs keeps high-card & scrubs PII",
                    "attributes/cardinality_guard" not in pipes["logs"]["processors"]
                    and "transform/pii_scrub" in pipes["logs"]["processors"],
                )

            # Verify Compose resource/healthcheck/log guardrails
            comp = yaml.safe_load(files["docker-compose.yml"])
            svcs = comp["services"]
            all_hardened = all(
                bool(s.get("mem_limit"))
                and s.get("restart") == "unless-stopped"
                and bool(s.get("healthcheck"))
                and (s.get("logging") or {}).get("driver") == "json-file"
                for s in svcs.values()
            )
            check(f"[{label}] all {len(svcs)} compose services have mem_limit+restart+logging+healthcheck", all_hardened)

            # Verify cloud providers skip local storage containers
            if eff["metrics"]["provider"] not in ("victoriametrics", "prometheus"):
                check(f"[{label}] skips local metrics container", "victoriametrics" not in svcs and "prometheus" not in svcs)
            if eff["traces"]["provider"] in ("honeycomb", "datadog", "grafana-cloud", "otlp-external", "none"):
                check(f"[{label}] skips local traces container", "tempo" not in svcs and "jaeger" not in svcs)

            # Verify real docker compose config --quiet
            if has_docker:
                ok, out = docker_compose_config_ok(tdir / "generated" / "docker-compose.yml")
                check(f"[{label}] real `docker compose config --quiet`", ok, out)

    # Regression: cloud-hybrid's otlp-external placeholder endpoints must not leak into
    # other providers the user switches to without giving an endpoint.
    leak_eff = resolve_config(
        {
            "version": 1,
            "presets": ["cloud-hybrid"],
            "metrics": {"provider": "aws-amp", "aws_region": "ap-southeast-1"},
            "traces": {"provider": "honeycomb"},
            "logs": {"provider": "aliyun-sls", "aliyun_project": "p1", "aliyun_logstore": "l1"},
        }
    )
    leak_otel = yaml.safe_load(render_all(leak_eff, REPO_ROOT)[0]["otel/otel-collector.yaml"])
    leak_exp = leak_otel["exporters"]
    check(
        "cloud-hybrid placeholder endpoint not leaked into honeycomb",
        leak_exp["otlp/honeycomb"]["endpoint"] == "api.honeycomb.io:443",
        str(leak_exp["otlp/honeycomb"]),
    )
    check(
        "cloud-hybrid placeholder endpoint not leaked into aws-amp / aliyun-sls",
        "otlp.example.com" not in yaml.safe_dump(leak_exp),
        yaml.safe_dump(leak_exp),
    )
    kept_eff = resolve_config({"version": 1, "presets": ["cloud-hybrid"], "traces": {"provider": "honeycomb", "external_endpoint": "api.eu1.honeycomb.io:443"}})
    check(
        "explicit external_endpoint still honored after provider switch",
        kept_eff["traces"]["external_endpoint"] == "api.eu1.honeycomb.io:443"
        and kept_eff["metrics"]["external_endpoint"] == "https://otlp.example.com/v1/metrics",
    )

    # aws-amp without external_endpoint: warn (never error, even strict) + region-aware placeholder
    amp_raw = {"version": 1, "presets": ["cloud-hybrid"], "metrics": {"provider": "aws-amp", "aws_region": "eu-west-1"}}
    amp_eff = resolve_config(amp_raw)
    amp_errs, amp_warns = validate_semantics(amp_eff, REPO_ROOT, strict=True)
    check(
        "aws-amp without external_endpoint warns (not an error, even with strict)",
        not any("aws-amp" in e for e in amp_errs) and any("aws-amp" in w and "eu-west-1" in w for w in amp_warns),
        f"errors={amp_errs} warnings={amp_warns}",
    )
    amp_otel = yaml.safe_load(render_all(amp_eff, REPO_ROOT)[0]["otel/otel-collector.yaml"])
    check(
        "aws-amp placeholder endpoint uses aws_region and an obvious ws-REPLACE-ME workspace",
        amp_otel["exporters"]["prometheusremotewrite/aws_amp"]["endpoint"]
        == "https://aps-workspaces.eu-west-1.amazonaws.com/workspaces/ws-REPLACE-ME/api/v1/remote_write",
    )
    amp_set = resolve_config({**amp_raw, "metrics": {**amp_raw["metrics"], "external_endpoint": "https://aps-workspaces.eu-west-1.amazonaws.com/workspaces/ws-1/api/v1/remote_write"}})
    check("aws-amp with external_endpoint has no warning", not any("aws-amp" in w for w in validate_semantics(amp_set, REPO_ROOT)[1]))
    with tempfile.TemporaryDirectory(prefix="keel-stack-amp-") as amp_td:
        (pathlib.Path(amp_td) / "stack.yml").write_text(yaml.safe_dump(amp_raw), encoding="utf-8")
        amp_sync = run_cli(["sync"], pathlib.Path(amp_td))
        check("keel-stack sync surfaces the aws-amp warning and still succeeds", amp_sync.returncode == 0 and "aws-amp" in amp_sync.stderr, amp_sync.stderr)

    # Host/server monitoring is out of scope: nothing host-level is rendered by any preset
    for preset in ("minimal", "full-oss", "cloud-hybrid"):
        h_files, _ = render_all(resolve_config({"version": 1, "presets": [preset, "saas-pg-redis"]}), REPO_ROOT)
        h_comp = yaml.safe_load(h_files["docker-compose.yml"])
        h_all = "".join(h_files.values())
        check(
            f"[{preset}] no host monitoring: no node-exporter service, scrape job, HostDown/HostDisk alerts or host inhibition",
            "node-exporter" not in h_comp["services"]
            and "node_exporter" not in h_all
            and "KeelStackHost" not in h_all
            and 'scope=~"container|host"' not in h_all,
        )
    dash02 = (REPO_ROOT / "keel_stack" / "dashboards" / "02-docker-container-health.json").read_text(encoding="utf-8")
    check("dashboard 02 has no host panels (node_* metrics)", "node_" not in dash02 and "Host" not in json.loads(dash02)["title"])
    legacy_eff = resolve_config({"version": 1, "presets": ["minimal"], "collectors": {"node_exporter": True}})
    check("legacy collectors.node_exporter: true still passes schema", not validate_against_schema({"version": 1, "collectors": {"node_exporter": True}}))
    legacy_files, _ = render_all(legacy_eff, REPO_ROOT)
    check(
        "legacy collectors.node_exporter: true is ignored (nothing rendered) and warns",
        "node-exporter" not in yaml.safe_load(legacy_files["docker-compose.yml"])["services"]
        and any("node_exporter" in w for w in validate_semantics(legacy_eff, REPO_ROOT)[1]),
    )

    # Verify PII scrub covers all 12 sensitive keys
    full_eff = resolve_config({"version": 1, "presets": ["full-oss"]})
    full_files, _ = render_all(full_eff, REPO_ROOT)
    otel_text = full_files["otel/otel-collector.yaml"]
    check(
        "PII scrub covers all 12 sensitive keys",
        all(k in otel_text for k in DEFAULT_PII_REDACT_KEYS),
    )

    # Verify Grafana GitOps provisioning: Tempo <-> Loki correlation + Exemplars + 4 dashboards
    ds_doc = yaml.safe_load(full_files["grafana/provisioning/datasources/datasources.yml"])
    ds_by_uid = {d["uid"]: d for d in ds_doc["datasources"]}
    check("Grafana VictoriaMetrics has exemplar -> Tempo", ds_by_uid["keel-metrics"]["jsonData"]["exemplarTraceIdDestinations"][0]["datasourceUid"] == "keel-tempo")
    check("Grafana Loki has derivedFields -> Tempo", ds_by_uid["keel-loki"]["jsonData"]["derivedFields"][0]["datasourceUid"] == "keel-tempo")
    check("Grafana Tempo has tracesToLogsV2 -> Loki", ds_by_uid["keel-tempo"]["jsonData"]["tracesToLogsV2"]["datasourceUid"] == "keel-loki")
    dash_files = [k for k in full_files if k.startswith("grafana/dashboards/") and k.endswith(".json")]
    check("4 prebuilt Grafana JSON dashboards rendered", len(dash_files) == 4, str(dash_files))
    for df in dash_files:
        parsed = json.loads(full_files[df])
        check(f"dashboard valid JSON with panels: {df}", bool(parsed.get("uid")) and len(parsed.get("panels", [])) >= 4)

    # Verify Loki compactor retention & Tempo block retention
    loki_doc = yaml.safe_load(full_files["loki/loki.yaml"])
    check("Loki compactor retention_enabled + 336h (14d)", loki_doc["compactor"]["retention_enabled"] is True and loki_doc["limits_config"]["retention_period"] == "336h")
    tempo_doc = yaml.safe_load(full_files["tempo/tempo.yaml"])
    check("Tempo block_retention 168h (7d)", tempo_doc["compactor"]["compaction"]["block_retention"] == "168h")


# ---------------------------------------------------------------------------
# 3. CLI lifecycle: init, sync --check, drift detection, status --json
# ---------------------------------------------------------------------------
def test_cli_lifecycle() -> None:
    print("\n[3/7] CLI init / sync / drift / status tests")
    with tempfile.TemporaryDirectory(prefix="keel-stack-cli-") as td:
        tdir = pathlib.Path(td)
        p_init = run_cli(["init", "--preset", "full-oss,saas-pg-redis,secure-ingress", "--name", "acme-obs"], tdir)
        check("cli init succeeds in external dir", p_init.returncode == 0, p_init.stderr)
        check("cli init creates stack.yml + .env.example + schema + generated/", (tdir / "stack.yml").is_file() and (tdir / ".env.example").is_file() and (tdir / ".keel-stack" / "schema.json").is_file() and (tdir / "generated" / "docker-compose.yml").is_file())
        check("cli init copies self-contained alert-relay-src", (tdir / "generated" / "alert-relay-src" / "Dockerfile").is_file())

        p_check = run_cli(["check"], tdir)
        check("cli check passes after init (including real docker compose config)", p_check.returncode == 0, p_check.stderr)

        p_sync_chk = run_cli(["sync", "--check"], tdir)
        check("cli sync --check passes when clean", p_sync_chk.returncode == 0, p_sync_chk.stderr)

        # Introduce drift in stack.yml and verify sync --check & up catch it
        st = (tdir / "stack.yml").read_text(encoding="utf-8") + "\ncollectors:\n  cron_max_age_seconds: 1200\n"
        (tdir / "stack.yml").write_text(st, encoding="utf-8")
        p_drift = run_cli(["sync", "--check"], tdir)
        check("cli sync --check detects drift", p_drift.returncode != 0)
        p_up_drift = run_cli(["up"], tdir)
        check("cli up blocks launch when drifted", p_up_drift.returncode != 0 and "drift" in (p_up_drift.stderr + p_up_drift.stdout).lower() or "out of sync" in p_up_drift.stderr.lower())

        # Re-sync and test status --json
        check("cli sync resolves drift", run_cli(["sync"], tdir).returncode == 0)
        p_st = run_cli(["status", "--json"], tdir)
        check("cli status --json succeeds", p_st.returncode == 0, p_st.stderr)
        st_data = json.loads(p_st.stdout)
        check("status reports drifted=False", st_data["drifted"] is False)
        check("status reports 6 slots + endpoints", st_data["slots"]["metrics"] == "victoriametrics" and st_data["slots"]["traces"] == "tempo" and "OTEL_EXPORTER_OTLP_ENDPOINT" in st_data["endpoints"] and "PROMQL_URL" in st_data["endpoints"])


# ---------------------------------------------------------------------------
# 4. Contract A / B / C integration tests (aligned with brizenchi/keel#1)
# ---------------------------------------------------------------------------
def test_keel_contracts() -> None:
    print("\n[4/7] keel Contracts A / B / C alignment tests")
    with tempfile.TemporaryDirectory(prefix="keel-stack-contracts-") as td:
        tdir = pathlib.Path(td)
        sample_rules = tdir / "ops" / "keel-alert-rules.yml"
        sample_rules.parent.mkdir(parents=True)
        shutil.copy2(REPO_ROOT / "examples" / "keel-alert-rules.sample.yml", sample_rules)

        stack_cfg = {
            "version": 1,
            "name": "contract-test",
            "presets": ["full-oss", "secure-ingress"],
            "ingress": {"provider": "caddy", "domain": "obs.acme.io"},
            "services": [
                {
                    "name": "billing-api",
                    "health_url": "https://billing.acme.io/healthz",
                    "ready_url": "https://billing.acme.io/readyz",
                    "alert_route": "p0_prod",
                    "keel_alert_rules": "ops/keel-alert-rules.yml",
                }
            ],
        }
        (tdir / "stack.yml").write_text(yaml.safe_dump(stack_cfg, sort_keys=False), encoding="utf-8")
        p_sync = run_cli(["sync"], tdir)
        check("Contract A: sync imports ops/keel-alert-rules.yml", p_sync.returncode == 0, p_sync.stderr)

        rules_doc = yaml.safe_load((tdir / "generated" / "alerts" / "rules.yml").read_text(encoding="utf-8"))
        all_alert_names = [r["alert"] for g in rules_doc["groups"] for r in g["rules"] if "alert" in r]
        check(
            "Contract A: merged KeelServiceHighErrorRate & KeelServiceHighLatencyP95",
            "KeelServiceHighErrorRate" in all_alert_names and "KeelServiceHighLatencyP95" in all_alert_names,
            str(all_alert_names),
        )
        scrape_text = (tdir / "generated" / "metrics" / "scrape.yml").read_text(encoding="utf-8")
        check("Contract A: service health_url & ready_url auto-added to blackbox scrape", "https://billing.acme.io/healthz" in scrape_text and "https://billing.acme.io/readyz" in scrape_text)

        # Contract B: Grafana dashboard annotation overlay matches `deploy` tag sent by keel release.yml
        dash01 = json.loads((tdir / "generated" / "grafana" / "dashboards" / "01-saas-service-overview.json").read_text(encoding="utf-8"))
        ann_tags = [t for a in dash01["annotations"]["list"] for t in (a.get("target") or {}).get("tags", [])]
        check("Contract B: 01-saas-service-overview overlays 'deploy' annotation tag", "deploy" in ann_tags and "deployment" in ann_tags)

        # Contract C: Caddyfile exposes Bearer-authenticated /promql/* and /api/v1/query*
        caddy = (tdir / "generated" / "caddy" / "Caddyfile").read_text(encoding="utf-8")
        check(
            "Contract C: Caddyfile exposes PromQL with Bearer PROMQL_BEARER_TOKEN",
            "handle_path /promql/*" in caddy and "PROMQL_BEARER_TOKEN" in caddy and "reverse_proxy victoriametrics:8428" in caddy,
        )
        check(
            "Contract C: Caddyfile exposes OTLP with Bearer OTLP_BEARER_TOKEN & /healthz",
            "OTLP_BEARER_TOKEN" in caddy and "handle /healthz" in caddy,
        )

        # Contract A negative test: malformed rule file is rejected
        sample_rules.write_text("groups:\n  - name: broken\n    rules:\n      - alert: MissingExpr\n", encoding="utf-8")
        p_bad = run_cli(["sync"], tdir)
        check("Contract A: malformed alert rules file rejected", p_bad.returncode != 0)


# ---------------------------------------------------------------------------
# 5. Live local HTTP mock server tests for alert-relay & keel-stack notify-test
# ---------------------------------------------------------------------------
def test_live_notify_and_alert_relay() -> None:
    print("\n[5/7] Live HTTP mock tests for notify-test & services/alert-relay")
    received_primary: list[dict[str, Any]] = []
    received_fallback: list[dict[str, Any]] = []
    received_pagerduty: list[dict[str, Any]] = []
    mode = {"primary": "ok", "fail_first_n": 0}
    attempts_counter = {"primary": 0}

    class MockWebhookHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            if self.path == "/primary":
                attempts_counter["primary"] += 1
                received_primary.append(body)
                if mode["primary"] == "ok":
                    resp = {"code": 0, "msg": "success"}
                elif mode["primary"] == "flaky_code":
                    if attempts_counter["primary"] <= mode["fail_first_n"]:
                        resp = {"code": 11232, "msg": "frequency limit"}
                    else:
                        resp = {"code": 0, "msg": "ok after retry"}
                else:
                    resp = {"code": 19021, "msg": "forced failure"}
                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if self.path in ("/pagerduty", "/pagerduty-reject"):
                received_pagerduty.append(body)
                ok_pd = self.path == "/pagerduty"
                raw = json.dumps({"status": "success" if ok_pd else "invalid event", "dedup_key": "k"}).encode("utf-8")
                self.send_response(202)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if self.path == "/fallback":
                received_fallback.append(body)
                raw = json.dumps({"StatusCode": 0, "StatusMessage": "success"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            self.send_response(404)
            self.end_headers()

    mock_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), MockWebhookHandler)
    mock_port = mock_srv.server_address[1]
    mock_thread = threading.Thread(target=mock_srv.serve_forever, daemon=True)
    mock_thread.start()

    secret = "test-feishu-hmac-secret"
    primary_url = f"http://127.0.0.1:{mock_port}/primary"
    fallback_url = f"http://127.0.0.1:{mock_port}/fallback"

    try:
        with tempfile.TemporaryDirectory(prefix="keel-stack-notify-") as td:
            tdir = pathlib.Path(td)
            run_cli(["init", "--preset", "full-oss"], tdir)

            # Case A: Feishu code==0 + exact HMAC-SHA256 verification
            received_primary.clear()
            attempts_counter["primary"] = 0
            mode["primary"] = "ok"
            p_ok = run_cli(
                ["notify-test", "--route", "p0_prod", "--retry-delay", "0.01"],
                tdir,
                env_extra={
                    "ALERT_WEBHOOK_P0_PROD": primary_url,
                    "FEISHU_SIGN_SECRET": secret,
                },
            )
            check("notify-test Feishu code==0 succeeds", p_ok.returncode == 0, p_ok.stderr)
            check("notify-test sent exactly 1 request", len(received_primary) == 1)
            sent = received_primary[0]
            ts = sent.get("timestamp", "")
            expected_sig = base64.b64encode(
                hmac.new(f"{ts}\n{secret}".encode("utf-8"), b"", digestmod=hashlib.sha256).digest()
            ).decode("utf-8")
            check("notify-test HMAC-SHA256 signature matches exact Feishu spec", sent.get("sign") == expected_sig and bool(ts))

            # Case B: HTTP 200 with Feishu code!=0 triggers retry and succeeds on attempt 2
            received_primary.clear()
            attempts_counter["primary"] = 0
            mode["primary"] = "flaky_code"
            mode["fail_first_n"] = 1
            p_retry = run_cli(
                ["notify-test", "--route", "p0_prod", "--retry-delay", "0.01"],
                tdir,
                env_extra={"ALERT_WEBHOOK_P0_PROD": primary_url},
            )
            check("notify-test intercepts HTTP 200 code!=0 and retries to success", p_retry.returncode == 0 and attempts_counter["primary"] == 2, f"rc={p_retry.returncode}, attempts={attempts_counter['primary']}")

            # Case C: Persistent HTTP 200 code!=0 exhausts retries and fails over to ALERT_WEBHOOK_FALLBACK
            received_primary.clear()
            received_fallback.clear()
            attempts_counter["primary"] = 0
            mode["primary"] = "always_fail"
            p_fb = run_cli(
                ["notify-test", "--route", "p0_prod", "--retry-delay", "0.01"],
                tdir,
                env_extra={
                    "ALERT_WEBHOOK_P0_PROD": primary_url,
                    "ALERT_WEBHOOK_FALLBACK": fallback_url,
                },
            )
            check(
                "notify-test fails over to ALERT_WEBHOOK_FALLBACK after 3 primary retries",
                p_fb.returncode == 0 and attempts_counter["primary"] == 3 and len(received_fallback) == 1,
                f"rc={p_fb.returncode}, primary={attempts_counter['primary']}, fb={len(received_fallback)}",
            )
            fb_title = received_fallback[0]["card"]["header"]["title"]["content"]
            check("fallback card header carries [FALLBACK] prefix", fb_title.startswith("[FALLBACK]"), fb_title)

            # Case D: Live services/alert-relay server test
            relay_cfg = json.loads((tdir / "generated" / "alert-relay" / "config.json").read_text(encoding="utf-8"))
            relay_cfg["retry_delay_seconds"] = 0.01
            relay_cfg["service_runbooks"] = {"billing-api": "https://docs.acme.io/runbooks/billing"}
            relay_cfg["public_grafana_url"] = "https://obs.acme.io"

            os.environ["ALERT_WEBHOOK_P0_PROD"] = primary_url
            os.environ["ALERT_WEBHOOK_P1_OPS"] = primary_url
            os.environ["ALERT_WEBHOOK_FALLBACK"] = fallback_url
            os.environ["FEISHU_SIGN_SECRET"] = secret

            relay_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), relay_app.make_handler(relay_cfg))
            relay_port = relay_srv.server_address[1]
            relay_thread = threading.Thread(target=relay_srv.serve_forever, daemon=True)
            relay_thread.start()
            try:
                # 1. Dead-Man's-Switch /healthz
                with urllib.request.urlopen(f"http://127.0.0.1:{relay_port}/healthz", timeout=5) as r:
                    hz = json.loads(r.read().decode("utf-8"))
                check("alert-relay GET /healthz returns 200 ok", hz.get("status") == "ok" and hz.get("service") == "alert-relay")

                # 2. Alertmanager webhook -> signed Feishu card with 5m Grafana/Loki/Tempo + Runbook links
                received_primary.clear()
                attempts_counter["primary"] = 0
                mode["primary"] = "ok"
                am_payload = {
                    "status": "firing",
                    "alerts": [
                        {
                            "status": "firing",
                            "labels": {
                                "alertname": "KeelServiceHighErrorRate",
                                "severity": "critical",
                                "service": "billing-api",
                                "route": "p0_prod",
                            },
                            "annotations": {
                                "summary": "High 5xx error rate on billing-api",
                                "description": "5xx error rate exceeded 0.01 over 5m.",
                            },
                            "startsAt": "2026-12-22T07:00:00Z",
                        }
                    ],
                }
                req = urllib.request.Request(
                    f"http://127.0.0.1:{relay_port}/webhook/alertmanager",
                    data=json.dumps(am_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    am_res = json.loads(r.read().decode("utf-8"))
                check("alert-relay /webhook/alertmanager delivers ok", am_res.get("ok") is True and len(received_primary) == 1)
                card = received_primary[0]["card"]
                card_str = json.dumps(card)
                check(
                    "alert-relay Feishu card includes 5m Grafana, Loki, Tempo & Runbook links",
                    "https://obs.acme.io/d/keel-saas-overview" in card_str
                    and "Loki" in card_str
                    and "Tempo" in card_str
                    and "https://docs.acme.io/runbooks/billing" in card_str
                    and "var-service=billing-api" in card_str,
                )
                check("alert-relay card header is red for P0", card["header"]["template"] == "red")

                # 3. Grafana webhook
                received_primary.clear()
                gf_payload = {
                    "status": "resolved",
                    "alerts": [
                        {
                            "status": "resolved",
                            "labels": {"alertname": "HighLatency", "severity": "P1", "service": "billing-api"},
                            "annotations": {"summary": "Latency recovered"},
                        }
                    ],
                }
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{relay_port}/webhook/grafana",
                    data=json.dumps(gf_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req2, timeout=5) as r:
                    gf_res = json.loads(r.read().decode("utf-8"))
                check("alert-relay /webhook/grafana handles resolved alert (green header)", gf_res.get("ok") is True and received_primary[0]["card"]["header"]["template"] == "green")

                # 4. /metrics endpoint
                with urllib.request.urlopen(f"http://127.0.0.1:{relay_port}/metrics", timeout=5) as r:
                    m_txt = r.read().decode("utf-8")
                check("alert-relay GET /metrics exposes keel_alert_relay_deliveries_total", "keel_alert_relay_up 1" in m_txt and "keel_alert_relay_deliveries_total" in m_txt)

                # 5. Malformed / oversized request bodies get a clean 4xx (no dropped connection)
                def raw_post(content_length: str, body: bytes = b"") -> int:
                    conn = http.client.HTTPConnection("127.0.0.1", relay_port, timeout=5)
                    try:
                        conn.putrequest("POST", "/webhook/alertmanager")
                        conn.putheader("Content-Type", "application/json")
                        conn.putheader("Content-Length", content_length)
                        conn.endheaders(body)
                        return conn.getresponse().status
                    finally:
                        conn.close()

                check("alert-relay rejects non-numeric Content-Length with 400", raw_post("abc") == 400)
                check("alert-relay rejects negative Content-Length with 400", raw_post("-1") == 400)
                check("alert-relay rejects oversized body with 413", raw_post(str(relay_app.MAX_BODY_BYTES + 1)) == 413)
                check("alert-relay rejects non-UTF-8 body with 400", raw_post("2", b"\xff\xfe") == 400)
                check("alert-relay rejects invalid JSON with 400", raw_post("5", b"{oops") == 400)
            finally:
                relay_srv.shutdown()
                relay_srv.server_close()

            # Case E: one shared notifier + PagerDuty receipt check + optional webhook token
            import keel_stack.notify as shared_notify

            check(
                "alert-relay delivers via the shared keel_stack.notify module (no duplicate copy)",
                relay_app.notify is shared_notify and not hasattr(relay_app, "validate_receipt") and not hasattr(relay_app, "build_payload"),
            )
            pd_cfg = dict(relay_cfg, provider="pagerduty")
            os.environ["ALERT_WEBHOOK_FALLBACK"] = ""
            os.environ["ALERT_RELAY_WEBHOOK_TOKEN"] = "s3cret-token"
            os.environ["PAGERDUTY_ROUTING_KEY"] = "rk-123"
            pd_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), relay_app.make_handler(pd_cfg))
            os.environ.pop("ALERT_RELAY_WEBHOOK_TOKEN", None)
            pd_port = pd_srv.server_address[1]
            threading.Thread(target=pd_srv.serve_forever, daemon=True).start()

            def relay_post(payload: dict[str, Any], auth: str | None) -> tuple[int, dict[str, Any]]:
                headers = {"Content-Type": "application/json"}
                if auth is not None:
                    headers["Authorization"] = auth
                req = urllib.request.Request(
                    f"http://127.0.0.1:{pd_port}/webhook/alertmanager",
                    data=json.dumps(payload).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        return r.status, json.loads(r.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8") or "{}")

            pd_alert = {
                "status": "firing",
                "alerts": [{"status": "firing", "labels": {"alertname": "HighErrorRate", "severity": "P0", "service": "billing-api"}, "annotations": {"summary": "5xx"}}],
            }
            try:
                os.environ["ALERT_WEBHOOK_P0_PROD"] = f"http://127.0.0.1:{mock_port}/pagerduty"
                received_pagerduty.clear()
                st_none, _ = relay_post(pd_alert, None)
                st_bad, _ = relay_post(pd_alert, "Bearer wrong")
                check("webhook token: missing/wrong Authorization rejected with 401", st_none == 401 and st_bad == 401 and not received_pagerduty)

                st_ok, res_ok = relay_post(pd_alert, "Bearer s3cret-token")
                pd_body = received_pagerduty[-1] if received_pagerduty else {}
                check(
                    "alert-relay PagerDuty: accepted receipt -> delivered, trigger event with routing key",
                    st_ok == 200 and res_ok["results"][0]["delivered"] is True
                    and pd_body.get("event_action") == "trigger" and pd_body.get("routing_key") == "rk-123"
                    and pd_body["payload"]["severity"] == "critical",
                    json.dumps(res_ok),
                )
                resolved = {"status": "resolved", "alerts": [dict(pd_alert["alerts"][0], status="resolved")]}
                relay_post(resolved, "Bearer s3cret-token")
                check(
                    "alert-relay PagerDuty: resolved alert sends resolve with same dedup_key",
                    received_pagerduty[-1].get("event_action") == "resolve" and received_pagerduty[-1].get("dedup_key") == pd_body.get("dedup_key"),
                )

                os.environ["ALERT_WEBHOOK_P0_PROD"] = f"http://127.0.0.1:{mock_port}/pagerduty-reject"
                st_rej, res_rej = relay_post(pd_alert, "Bearer s3cret-token")
                check(
                    "alert-relay PagerDuty: non-success receipt status is a failed delivery (502)",
                    st_rej == 502 and res_rej["results"][0]["delivered"] is False and "PagerDuty status=invalid event" in res_rej["results"][0]["detail"],
                    json.dumps(res_rej),
                )
            finally:
                pd_srv.shutdown()
                pd_srv.server_close()
                for k in ("ALERT_WEBHOOK_P0_PROD", "ALERT_WEBHOOK_P1_OPS", "ALERT_WEBHOOK_FALLBACK", "FEISHU_SIGN_SECRET", "PAGERDUTY_ROUTING_KEY"):
                    os.environ.pop(k, None)

            # Rendered build context is self-contained: app.py imports keel_notify.py beside it
            gen_src = tdir / "generated" / "alert-relay-src"
            notify_copy = gen_src / "keel_notify.py"
            check(
                "rendered alert-relay-src ships keel_notify.py identical to keel_stack/notify.py",
                notify_copy.is_file() and notify_copy.read_text(encoding="utf-8") == (REPO_ROOT / "keel_stack" / "notify.py").read_text(encoding="utf-8"),
            )
            probe = subprocess.run(
                [sys.executable, "-c", "import sys; sys.path.insert(0, '.'); import app; print(app.notify.__name__)"],
                cwd=str(gen_src),
                capture_output=True,
                text=True,
            )
            check("rendered alert-relay app imports bundled keel_notify (container layout)", probe.stdout.strip() == "keel_notify", probe.stderr)
    finally:
        mock_srv.shutdown()
        mock_srv.server_close()


# ---------------------------------------------------------------------------
# 6. Security & stability guardrail checks
# ---------------------------------------------------------------------------
def test_security_and_stability_guardrails() -> None:
    print("\n[6/7] Security & stability guardrail tests")
    with tempfile.TemporaryDirectory(prefix="keel-stack-guard-") as td:
        tdir = pathlib.Path(td)

        # 1. Public unauthenticated 0.0.0.0 bind rejected
        (tdir / "stack.yml").write_text(
            yaml.safe_dump({"version": 1, "presets": ["minimal"], "network": {"bind_address": "0.0.0.0"}}),
            encoding="utf-8",
        )
        p1 = run_cli(["check"], tdir)
        check("guardrail catches 0.0.0.0 bind without Caddy", p1.returncode != 0 and "0.0.0.0" in p1.stderr, p1.stderr)

        # 2. Public OTLP exposure without Caddy rejected
        (tdir / "stack.yml").write_text(
            yaml.safe_dump({"version": 1, "presets": ["minimal"], "otel": {"expose_public": True}}),
            encoding="utf-8",
        )
        p2 = run_cli(["check"], tdir)
        check("guardrail catches otel.expose_public without Caddy", p2.returncode != 0 and "expose_public" in p2.stderr, p2.stderr)

        # 3. memory_limiter_mib >= mem_limit rejected
        (tdir / "stack.yml").write_text(
            yaml.safe_dump({"version": 1, "presets": ["minimal"], "otel": {"mem_limit": "256m", "memory_limiter_mib": 256}}),
            encoding="utf-8",
        )
        p3 = run_cli(["check"], tdir)
        check("guardrail catches otel.memory_limiter_mib >= mem_limit", p3.returncode != 0 and "memory_limiter_mib" in p3.stderr, p3.stderr)

        # 4. --strict catches disabled cardinality_guard & unauthenticated Caddy OTLP
        (tdir / "stack.yml").write_text(
            yaml.safe_dump(
                {
                    "version": 1,
                    "presets": ["minimal", "secure-ingress"],
                    "ingress": {"provider": "caddy", "auth_otlp": False},
                    "otel": {"cardinality_guard": {"enabled": False}},
                }
            ),
            encoding="utf-8",
        )
        run_cli(["sync"], tdir)
        p4 = run_cli(["check", "--strict"], tdir)
        check("guardrail --strict catches disabled cardinality_guard & auth_otlp=false", p4.returncode != 0 and "cardinality_guard" in p4.stderr and "auth_otlp" in p4.stderr, p4.stderr)

        # 5. Tampered generated/docker-compose.yml missing mem_limit & retention is caught
        (tdir / "stack.yml").write_text(yaml.safe_dump({"version": 1, "presets": ["minimal"]}), encoding="utf-8")
        run_cli(["sync"], tdir)
        comp_path = tdir / "generated" / "docker-compose.yml"
        comp = yaml.safe_load(comp_path.read_text(encoding="utf-8"))
        del comp["services"]["otel-collector"]["mem_limit"]
        del comp["services"]["grafana"]["healthcheck"]
        comp["services"]["victoriametrics"]["command"] = [
            c for c in comp["services"]["victoriametrics"]["command"] if not str(c).startswith("--retentionPeriod=")
        ]
        comp_path.write_text(yaml.safe_dump(comp, sort_keys=False), encoding="utf-8")
        p5 = run_cli(["check"], tdir)
        check("guardrail catches tampered compose missing mem_limit", p5.returncode != 0 and "mem_limit" in p5.stderr, p5.stderr)
        check("guardrail catches tampered compose missing healthcheck", p5.returncode != 0 and "healthcheck" in p5.stderr, p5.stderr)
        check("guardrail catches tampered compose missing retentionPeriod", p5.returncode != 0 and "retentionPeriod" in p5.stderr, p5.stderr)

        # 6. Missing retention in stack.yml rejected
        (tdir / "stack.yml").write_text(
            yaml.safe_dump({"version": 1, "presets": ["minimal"], "metrics": {"provider": "victoriametrics", "retention": ""}}),
            encoding="utf-8",
        )
        p6 = run_cli(["check"], tdir)
        check("guardrail catches empty/missing metrics.retention in stack.yml", p6.returncode != 0 and "retention" in p6.stderr, p6.stderr)


# ---------------------------------------------------------------------------
# 7. Starters syntax & Dockerfile compliance (keel docker-service contract)
# ---------------------------------------------------------------------------
def test_starters_and_dockerfiles() -> None:
    print("\n[7/7] Starters syntax & Dockerfile contract checks")

    # Python syntax compilation across repo
    py_files = [
        *sorted((REPO_ROOT / "keel_stack").rglob("*.py")),
        REPO_ROOT / "services" / "alert-relay" / "app.py",
        REPO_ROOT / "starters" / "python" / "app.py",
        REPO_ROOT / "tests" / "linkcheck.py",
    ]
    for pf in py_files:
        proc = subprocess.run([sys.executable, "-m", "py_compile", str(pf)], capture_output=True, text=True)
        check(f"py_compile {pf.relative_to(REPO_ROOT)}", proc.returncode == 0, proc.stderr)

    # Go syntax check (using gofmt -e, zero network required)
    if shutil.which("gofmt"):
        go_file = REPO_ROOT / "starters" / "go" / "main.go"
        proc = subprocess.run(["gofmt", "-e", str(go_file)], capture_output=True, text=True)
        check("Go starter syntax valid (gofmt -e)", proc.returncode == 0 and not proc.stderr, proc.stderr)

    # Node / TS starter syntax check (strip types or verify JSON + basic syntax)
    for jf in [REPO_ROOT / "starters" / "node-ts" / "package.json", REPO_ROOT / "starters" / "node-ts" / "tsconfig.json"]:
        try:
            json.loads(jf.read_text(encoding="utf-8"))
            check(f"valid JSON: {jf.relative_to(REPO_ROOT)}", True)
        except Exception as exc:
            check(f"valid JSON: {jf.relative_to(REPO_ROOT)}", False, str(exc))

    if shutil.which("node"):
        # Check Node version >= 22.6 supports --experimental-strip-types or test parse
        for ts_file in [
            REPO_ROOT / "starters" / "node-ts" / "src" / "instrumentation.ts",
            REPO_ROOT / "starters" / "node-ts" / "src" / "server.ts",
        ]:
            proc = subprocess.run(["node", "--check", str(ts_file)], capture_output=True, text=True)
            if proc.returncode != 0 and "ERR_UNKNOWN_FILE_EXTENSION" not in proc.stderr:
                # Node <23 doesn't parse TS with --check; try experimental strip-types
                proc2 = subprocess.run(["node", "--experimental-strip-types", "--check", str(ts_file)], capture_output=True, text=True)
                ok = proc2.returncode == 0
                detail = proc2.stderr
            else:
                ok = proc.returncode == 0
                detail = proc.stderr
            check(f"Node TS syntax check {ts_file.relative_to(REPO_ROOT)}", ok, detail)

    # App snippet YAML valid
    snippet = yaml.safe_load((REPO_ROOT / "starters" / "docker-compose.app-snippet.yml").read_text(encoding="utf-8"))
    check("starters/docker-compose.app-snippet.yml valid YAML", "OTEL_EXPORTER_OTLP_ENDPOINT" in snippet["services"]["my-saas-api"]["environment"])

    # Dockerfile compliance checks (non-root USER + real HEALTHCHECK, matching keel docker-service)
    for df in [
        REPO_ROOT / "services" / "alert-relay" / "Dockerfile",
        REPO_ROOT / "starters" / "go" / "Dockerfile",
        REPO_ROOT / "starters" / "node-ts" / "Dockerfile",
        REPO_ROOT / "starters" / "python" / "Dockerfile",
    ]:
        text = df.read_text(encoding="utf-8")
        final_stage = text.rsplit("FROM ", 1)[-1]
        has_user = any(
            line.strip().startswith("USER ") and line.strip().split()[1] not in ("root", "0")
            for line in final_stage.splitlines()
        )
        has_hc = any(
            line.strip().startswith("HEALTHCHECK ") and "NONE" not in line.upper()
            for line in final_stage.splitlines()
        )
        check(f"Dockerfile non-root USER + HEALTHCHECK: {df.relative_to(REPO_ROOT)}", has_user and has_hc)


def main() -> int:
    test_schema_validation()
    test_multi_provider_rendering_and_compose()
    test_cli_lifecycle()
    test_keel_contracts()
    test_live_notify_and_alert_relay()
    test_security_and_stability_guardrails()
    test_starters_and_dockerfiles()

    total = PASSED + FAILED
    print(f"\nSummary: {PASSED}/{total} checks passed, {FAILED} failed.")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
