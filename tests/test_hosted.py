#!/usr/bin/env python3
"""Hosted-only mode, the relay token in generated Compose, and alert-relay's Sentry routing."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "services" / "alert-relay"))

import app as relay_app  # noqa: E402
from keel_stack.config import is_hosted_only, resolve_config  # noqa: E402
from keel_stack.renderers import render_all  # noqa: E402

CLI = str(REPO_ROOT / "bin" / "keel-stack")
PASSED = 0
FAILED = 0

HOSTED = {
    "version": 1,
    "name": "hosted-demo",
    "providers": {
        "errors": {"provider": "sentry", "project": "mono", "tag_key": "server_name"},
        "uptime": "betterstack",
        "heartbeat": "betterstack",
        "notify": {"provider": "feishu", "relay_url": "https://relay.example.com"},
    },
    "services": [
        {"name": "api", "tier": "critical", "probes": {"readiness": "https://api.example.com/readyz"}},
        {"name": "jobs", "kind": "worker", "tier": "standard", "heartbeats": [{"name": "jobs-tick", "max_age": "15m"}]},
        {"name": "billing", "tier": "best-effort", "probes": {"liveness": "https://billing.example.com/"},
         "providers": {"errors": {"provider": "sentry", "project": "billing-prod"}}},
    ],
}


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name}" + (f" :: {detail}" if detail else ""), file=sys.stderr)


def test_hosted_mode() -> None:
    print("\n[hosted 1] Hosted-only mode renders only alert-relay")
    check("providers + no presets / self-hosted slots -> hosted-only", is_hosted_only(HOSTED))
    check("presets: [] -> hosted-only", is_hosted_only({"version": 1, "presets": []}))
    check("no providers -> self-hosted minimal as before", not is_hosted_only({"version": 1}) and resolve_config({"version": 1})["presets"] == ["minimal"])
    check("a self-hosted slot key keeps the self-hosted stack", not is_hosted_only({**HOSTED, "metrics": {"retention": "7d"}}))

    eff = resolve_config(HOSTED)
    files, _ = render_all(eff, REPO_ROOT)
    check(
        "hosted: only alert-relay files, the health catalog and state are rendered",
        sorted(files) == sorted([
            ".keel-stack-state.json", "alert-relay-src/Dockerfile", "alert-relay-src/app.py", "alert-relay-src/keel_ingest.py", "alert-relay-src/keel_notify.py",
            "alert-relay/config.json", "docker-compose.yml", "health/catalog.json",
        ]),
        str(sorted(files)),
    )
    compose = yaml.safe_load(files["docker-compose.yml"])
    relay = compose["services"].get("alert-relay", {})
    check("hosted: Compose has only alert-relay", list(compose["services"]) == ["alert-relay"], str(list(compose["services"])))
    check(
        "hosted: alert-relay keeps the guardrails (restart, mem_limit, log rotation, healthcheck)",
        relay.get("restart") == "unless-stopped" and relay.get("mem_limit") and relay.get("healthcheck")
        and relay.get("logging", {}).get("options", {}).get("max-size") == "20m",
    )
    check("relay token is passed to alert-relay from the environment", relay["environment"].get("ALERT_RELAY_WEBHOOK_TOKEN") == "${ALERT_RELAY_WEBHOOK_TOKEN:-}")

    cfg = json.loads(files["alert-relay/config.json"])
    check(
        "relay config routes managed services by tier and knows how to name Sentry services",
        cfg["service_routes"] == {"api": "p0_prod", "jobs": "p1_ops", "billing": "p1_ops"}
        and cfg["sentry_service_tags"] == {"billing-prod": "server_name", "mono": "server_name"}
        and cfg["sentry_project_services"] == {"billing-prod": "billing"}
        and cfg["public_grafana_url"] == "",
        json.dumps(cfg)[:500],
    )

    with tempfile.TemporaryDirectory(prefix="keel-hosted-") as td:
        tdir = pathlib.Path(td)
        (tdir / "stack.yml").write_text(yaml.safe_dump(HOSTED), encoding="utf-8")
        p = subprocess.run([CLI, "sync"], cwd=str(tdir), capture_output=True, text=True)
        c = subprocess.run([CLI, "check", "--strict"], cwd=str(tdir), capture_output=True, text=True)
        check("hosted: sync + check --strict pass", p.returncode == 0 and c.returncode == 0, p.stderr + c.stdout + c.stderr)
        st = subprocess.run([CLI, "status", "--json"], cwd=str(tdir), capture_output=True, text=True)
        check("hosted: status works", st.returncode == 0 and json.loads(st.stdout)["presets"] == [], st.stderr)


def test_self_hosted_token() -> None:
    print("\n[hosted 2] Self-hosted Alertmanager / Grafana authenticate to alert-relay")
    files, _ = render_all(resolve_config({"version": 1, "presets": ["minimal"]}), REPO_ROOT)
    compose = yaml.safe_load(files["docker-compose.yml"])
    am = compose["services"]["alertmanager"]
    am_cfg = yaml.safe_load(files["alertmanager/alertmanager.yml"])
    hook = am_cfg["receivers"][0]["webhook_configs"][0]
    check(
        "Alertmanager reads the token from a file written at container start (never in generated/)",
        hook["http_config"]["authorization"] == {"type": "Bearer", "credentials_file": "/tmp/alert-relay-token"}
        and "/tmp/alert-relay-token" in am["command"][0] and "$${ALERT_RELAY_WEBHOOK_TOKEN:-}" in am["command"][0]
        and am["environment"]["ALERT_RELAY_WEBHOOK_TOKEN"] == "${ALERT_RELAY_WEBHOOK_TOKEN:-}",
        json.dumps(am)[:400],
    )
    graf = yaml.safe_load(files["grafana/provisioning/alerting/contact-points.yml"])
    url = graf["contactPoints"][0]["receivers"][0]["settings"]["url"]
    check(
        "Grafana contact point carries ?token=${ALERT_RELAY_WEBHOOK_TOKEN}, expanded by Grafana from its environment",
        url.endswith("?token=${ALERT_RELAY_WEBHOOK_TOKEN}") and compose["services"]["grafana"]["environment"]["ALERT_RELAY_WEBHOOK_TOKEN"] == "${ALERT_RELAY_WEBHOOK_TOKEN:-}",
        url,
    )
    all_text = "".join(files.values())
    check("no token value is ever rendered", "relay-secret" not in all_text)


def test_relay_sentry_routing() -> None:
    print("\n[hosted 3] alert-relay names the service behind a Sentry alert and routes by it")
    cfg = json.loads(render_all(resolve_config(HOSTED), REPO_ROOT)[0]["alert-relay/config.json"])
    sent: list[dict[str, str]] = []
    orig = relay_app.deliver_reliable
    relay_app.deliver_reliable = lambda **kw: sent.append(kw) or {"delivered": True, "route": kw["route_name"]}  # type: ignore[assignment]
    try:
        def alert(project: str, tags: list[list[str]], level: str = "error") -> dict[str, str]:
            sent.clear()
            relay_app.process_sentry_webhook(cfg, {"project_slug": project, "level": level, "event": {"event_id": "", "title": "boom", "tags": tags}})
            return {"route": sent[0]["route_name"], "service": sent[0]["meta"]["service"]}

        check("shared project: service from the tag (server_name=jobs) -> standard -> p1_ops", alert("mono", [["server_name", "jobs"]]) == {"route": "p1_ops", "service": "jobs"})
        check("shared project: server_name=api -> critical -> p0_prod even for level error", alert("mono", [["server_name", "api"]]) == {"route": "p0_prod", "service": "api"})
        check("project used by one service maps to it even when the tag is missing (billing-prod -> billing)", alert("billing-prod", []) == {"route": "p1_ops", "service": "billing"})
        check("unknown project: falls back to severity routing", alert("other", [], level="fatal") == {"route": "p0_prod", "service": "other"})
    finally:
        relay_app.deliver_reliable = orig  # type: ignore[assignment]


def main() -> int:
    test_hosted_mode()
    test_self_hosted_token()
    test_relay_sentry_routing()
    print(f"\nHosted summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
