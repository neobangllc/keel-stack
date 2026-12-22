#!/usr/bin/env python3
"""Tests for `keel-stack doctor` against mocked provider APIs (no external calls)."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import mock_vendors as mv  # noqa: E402

CLI = str(REPO_ROOT / "bin" / "keel-stack")
FEISHU_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/0000-test"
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


def clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SENTRY_", "BETTERSTACK_", "ALERT_WEBHOOK", "FEISHU_"))}
    return env


def run(args: list[str], cwd: pathlib.Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run([CLI, *args], cwd=str(cwd), env=env, capture_output=True, text=True)


def write_stack(tdir: pathlib.Path) -> None:
    (tdir / "health").mkdir()
    (tdir / "health" / "billing-api.health.yml").write_text(
        (REPO_ROOT / "examples" / "health" / "billing-api.health.yml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tdir / "stack.yml").write_text(
        (REPO_ROOT / "examples" / "startup.stack.yml").read_text(encoding="utf-8"), encoding="utf-8"
    )


def mv_rule(key: str, value: str) -> dict[str, Any]:
    return {
        "name": f"keel-stack: new issue -> notify [{key}={value}]",
        "filters": [{"id": "sentry.rules.filters.tagged_event.TaggedEventFilter", "key": key, "match": "eq", "value": value}],
        "actions": [{"id": mv.WEBHOOK_ACTION, "service": "webhooks"}],
    }


def by_cap(report: dict[str, Any], service: str) -> dict[str, dict[str, Any]]:
    svc = next(s for s in report["services"] if s["name"] == service)
    return {c["capability"]: c for c in svc["capabilities"]}


def main() -> int:
    print("\n[doctor] keel-stack doctor against mocked Sentry / Better Stack / Feishu")
    state = mv.MockState()
    srv, base = mv.start(state)
    try:
        relay_hook = "https://relay.example.com/webhook/sentry"
        state.add_project("billing-api", "11", first_event=True, with_alert_path=relay_hook)
        state.monitors = [
            mv.monitor("https://billing.example.com/healthz"),
            mv.monitor("https://other.example.com/"),
            mv.monitor("https://billing.example.com/readyz/"),  # trailing slash still matches; page 2
        ]
        state.heartbeats = [mv.heartbeat("nightly-invoice-run")]

        with tempfile.TemporaryDirectory(prefix="keel-doctor-") as td:
            tdir = pathlib.Path(td)
            write_stack(tdir)
            env = clean_env()
            env.update(
                {
                    "SENTRY_URL": base,
                    "SENTRY_AUTH_TOKEN": mv.SENTRY_TOKEN,
                    "SENTRY_ORG": "acme",
                    "BETTERSTACK_API_URL": base,
                    "BETTERSTACK_API_TOKEN": mv.BETTERSTACK_TOKEN,
                    "ALERT_WEBHOOK_P0_PROD": FEISHU_URL,
                }
            )

            p = run(["doctor", "--json"], tdir, env)
            report = json.loads(p.stdout) if p.returncode == 0 else {}
            check("doctor --json exits 0 and emits JSON", p.returncode == 0 and report.get("version") == 1, p.stderr)
            b = by_cap(report, "billing-api")
            check("billing-api uptime ok: both probes covered (pagination + trailing slash)", b["uptime"]["status"] == "ok" and b["uptime"]["verified"], json.dumps(b["uptime"]))
            check("billing-api notify ok: Feishu webhook configured for p0_prod", b["notify"]["status"] == "ok")
            check(
                "billing-api errors ok: project, DSN, first event, webhook -> relay, new-issue rule",
                b["errors"]["status"] == "ok" and all(c["ok"] is not False for c in b["errors"]["checks"]),
                json.dumps(b["errors"], ensure_ascii=False),
            )
            check("billing-api heartbeat ok: nightly-invoice-run exists in Better Stack", b["heartbeat"]["status"] == "ok")
            check(
                "billing-api deploy_markers partial: no Sentry release yet, with a concrete next step",
                b["deploy_markers"]["status"] == "partial" and any("sentry-cli releases" in s for s in b["deploy_markers"]["next_steps"]),
            )
            svc_b = next(s for s in report["services"] if s["name"] == "billing-api")
            check("billing-api achieved level L2 (target L3)", svc_b["achieved_level"] == "L2" and svc_b["target_level"] == "L3", str(svc_b["achieved_level"]))

            w = by_cap(report, "web")
            check(
                "web uptime missing: /healthz not monitored, next step names the URL",
                w["uptime"]["status"] == "missing" and any("https://www.example.com/healthz" in s for s in w["uptime"]["next_steps"]),
            )
            check(
                "web errors missing: Sentry project absent, next step is keel-stack plan / apply",
                w["errors"]["status"] == "missing" and any("keel-stack apply --service web" in s for s in w["errors"]["next_steps"]),
            )
            check("web heartbeat n/a (no heartbeats declared)", w["heartbeat"]["status"] == "n/a")
            svc_w = next(s for s in report["services"] if s["name"] == "web")
            check("web has not reached L0", svc_w["achieved_level"] is None)

            check("doctor only reads provider APIs (no POST/PUT)", state.writes() == [], str(state.writes()))

            p_txt = run(["doctor"], tdir, env)
            check(
                "human output is Chinese, with statuses and next steps",
                "体检报告" in p_txt.stdout and "✅ 已接好" in p_txt.stdout and "❌ 没接" in p_txt.stdout and "→" in p_txt.stdout,
                p_txt.stdout[:400],
            )
            all_out = p.stdout + p.stderr + p_txt.stdout + p_txt.stderr
            check("tokens and the Feishu webhook URL never appear in output", mv.SENTRY_TOKEN not in all_out and mv.BETTERSTACK_TOKEN not in all_out and FEISHU_URL not in all_out)

            check("--fail-on missing exits 1 (web misses required capabilities)", run(["doctor", "--fail-on", "missing"], tdir, env).returncode == 1)
            check(
                "--service billing-api --fail-on missing exits 0",
                run(["doctor", "--service", "billing-api", "--fail-on", "missing"], tdir, env).returncode == 0,
            )
            check(
                "--service billing-api --fail-on partial exits 1 (deploy markers partial, required at L3)",
                run(["doctor", "--service", "billing-api", "--fail-on", "partial"], tdir, env).returncode == 1,
            )
            check("unknown --service exits 2", run(["doctor", "--service", "nope"], tdir, env).returncode == 2)

            # No credentials: degrade to declaration-only with explicit hints
            env_nc = clean_env()
            env_nc["ALERT_WEBHOOK_P0_PROD"] = FEISHU_URL
            calls_before = len(state.calls)
            p_nc = run(["doctor", "--json"], tdir, env_nc)
            rep_nc = json.loads(p_nc.stdout)
            bnc = by_cap(rep_nc, "billing-api")
            check(
                "no credentials: Sentry/Better Stack capabilities are 'unverified' with env hints",
                bnc["errors"]["status"] == "unverified" and bnc["uptime"]["status"] == "unverified"
                and any("SENTRY_AUTH_TOKEN" in s for s in bnc["errors"]["next_steps"]),
            )
            check("no credentials: no provider API calls made", len(state.calls) == calls_before)
            svc_nc = next(s for s in rep_nc["services"] if s["name"] == "billing-api")
            check(
                "no credentials: achieved level stays None, level_if_verified tells it is only unverified (L3)",
                svc_nc["achieved_level"] is None and svc_nc["level_if_verified"] == "L3",
                f"{svc_nc['achieved_level']} / {svc_nc.get('level_if_verified')}",
            )
            txt_nc = run(["doctor", "--service", "billing-api"], tdir, env_nc).stdout
            check("no credentials: text says the level is open only because of unverified items", "补齐凭据后最高可能 L3" in txt_nc, txt_nc[:300])
            with tempfile.TemporaryDirectory(prefix="keel-doctor-worker-") as wd:
                wdir = pathlib.Path(wd)
                wstack = {
                    "version": 1, "presets": ["minimal"],
                    "providers": {"uptime": "betterstack", "errors": "sentry", "heartbeat": "betterstack", "notify": "feishu"},
                    "services": [{"name": "cron-worker", "tier": "standard", "level": "L2", "heartbeats": [{"name": "tick", "max_age": "15m"}]}],
                }
                (wdir / "stack.yml").write_text(yaml.safe_dump(wstack), encoding="utf-8")
                rep_w = json.loads(run(["doctor", "--json"], wdir, env_nc).stdout)
                sw = rep_w["services"][0]
                up = {c["capability"]: c for c in sw["capabilities"]}["uptime"]
                check(
                    "kind api (default) without probes: uptime really missing, level_if_verified None, hint suggests kind: worker",
                    up["status"] == "missing" and sw["level_if_verified"] is None and any("kind: worker" in n for n in up["next_steps"]),
                    json.dumps(sw, ensure_ascii=False)[:400],
                )
                wstack["services"][0]["kind"] = "worker"
                (wdir / "stack.yml").write_text(yaml.safe_dump(wstack), encoding="utf-8")
                rep_w = json.loads(run(["doctor", "--json"], wdir, {**env_nc, "ALERT_WEBHOOK_P1_OPS": FEISHU_URL}).stdout)
                sw = rep_w["services"][0]
                caps = {c["capability"]: c for c in sw["capabilities"]}
                check(
                    "kind worker: uptime n/a, heartbeat required from L0; only unverified items left -> could reach L2 (no deploy markers declared)",
                    sw["kind"] == "worker" and caps["uptime"]["status"] == "n/a" and caps["heartbeat"]["required"]
                    and caps["heartbeat"]["status"] == "unverified" and sw["level_if_verified"] == "L2",
                    json.dumps(sw, ensure_ascii=False)[:500],
                )
                env_w = {**env_nc, "ALERT_WEBHOOK_P1_OPS": FEISHU_URL}
                env_w.pop("ALERT_WEBHOOK_P0_PROD", None)
                caps = {c["capability"]: c for c in json.loads(run(["doctor", "--json"], wdir, env_w).stdout)["services"][0]["capabilities"]}
                check("tier standard routes to p1_ops by default", caps["notify"]["status"] == "ok" and "p1_ops" in caps["notify"]["summary"], caps["notify"]["summary"])
                wstack["providers"]["notify"] = {"provider": "feishu", "tier_routes": {"standard": "p0_prod"}}
                (wdir / "stack.yml").write_text(yaml.safe_dump(wstack), encoding="utf-8")
                caps = {c["capability"]: c for c in json.loads(run(["doctor", "--json"], wdir, env_nc).stdout)["services"][0]["capabilities"]}
                check("providers.notify.tier_routes overrides the tier default", "p0_prod" in caps["notify"]["summary"] and caps["notify"]["status"] == "ok", caps["notify"]["summary"])
                wstack["services"][0].pop("heartbeats")
                (wdir / "stack.yml").write_text(yaml.safe_dump(wstack), encoding="utf-8")
                p_bad = run(["doctor"], wdir, env_nc)
                check("kind worker without heartbeats is rejected with an explanation", p_bad.returncode == 2 and "needs at least one heartbeat" in p_bad.stderr, p_bad.stderr[:300])
            with tempfile.TemporaryDirectory(prefix="keel-doctor-tag-") as gd:
                gdir = pathlib.Path(gd)
                state.add_project("mono", "31", first_event=True)
                state.sentry_plugins["mono"] = {"enabled": True, "config": [{"name": "urls", "value": relay_hook}]}
                state.sentry_rules["mono"] = [mv_rule("component", "api")]
                state.sentry_tag_values[("mono", "component")] = ["api"]
                gstack = {
                    "version": 1, "presets": ["minimal"],
                    "providers": {"errors": {"provider": "sentry", "project": "mono", "tag_key": "component"},
                                  "notify": {"provider": "feishu", "relay_url": "https://relay.example.com"}},
                    "services": [{"name": n, "tier": "critical", "level": "L1", "probes": {"readiness": f"https://{n}.example.com/"}} for n in ("api", "jobs")],
                }
                (gdir / "stack.yml").write_text(yaml.safe_dump(gstack), encoding="utf-8")
                rep_g = json.loads(run(["doctor", "--json"], gdir, env).stdout)
                ea, ej = by_cap(rep_g, "api")["errors"], by_cap(rep_g, "jobs")["errors"]
                check("shared project + tag_key: api has events tagged component=api and its own filtered rule -> ok", ea["status"] == "ok", json.dumps(ea, ensure_ascii=False)[:400])
                bad = {c["name"]: c["ok"] for c in ej["checks"]}
                check(
                    "shared project + tag_key: jobs is partial (no component=jobs events, no rule for it) even though the project has events",
                    ej["status"] == "partial" and bad.get("应用已上报过错误（tag component=jobs）") is False
                    and bad.get("新 issue 告警规则（发往 webhook），只看 component=jobs") is False
                    and any("component=jobs" in n for n in ej["next_steps"]),
                    json.dumps(ej, ensure_ascii=False)[:600],
                )
            calls_before = len(state.calls)
            p_off = run(["doctor", "--offline", "--json"], tdir, env)
            check("--offline never calls provider APIs even with credentials", json.loads(p_off.stdout)["offline"] is True and len(state.calls) == calls_before)

            # Rejected token: reported, not crashed
            state.reject_tokens = True
            rep_bad = json.loads(run(["doctor", "--json"], tdir, env).stdout)
            be = by_cap(rep_bad, "billing-api")["errors"]
            check("rejected token -> unverified with a clear message", be["status"] == "unverified" and "SENTRY_AUTH_TOKEN" in be["summary"], be["summary"])
            state.reject_tokens = False

            # Self-hosted (free) option: declaration/config checks only
            (tdir / "stack.yml").write_text(
                yaml.safe_dump({"version": 1, "presets": ["full-oss"], "services": [{"name": "api", "tier": "critical", "level": "L1", "probes": {"readiness": "https://api.example.com/readyz"}}]}),
                encoding="utf-8",
            )
            rep_self = json.loads(run(["doctor", "--json"], tdir, env).stdout)
            a = by_cap(rep_self, "api")
            check(
                "self-hosted stack: uptime/errors inferred keel-stack and ok; L2 reached (no heartbeats declared)",
                a["uptime"]["provider"] == "keel-stack" and a["uptime"]["status"] == "ok"
                and a["errors"]["provider"] == "keel-stack" and a["errors"]["status"] == "ok"
                and rep_self["services"][0]["achieved_level"] == "L2",
                json.dumps(a, ensure_ascii=False)[:500],
            )
    finally:
        srv.shutdown()
        srv.server_close()

    print(f"\nDoctor summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
