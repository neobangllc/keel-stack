#!/usr/bin/env python3
"""Tests for `keel-stack plan` / `apply` (Sentry + Feishu plugins) against mocked providers."""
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
sys.path.insert(0, str(REPO_ROOT / "tests"))

import mock_vendors as mv  # noqa: E402

CLI = str(REPO_ROOT / "bin" / "keel-stack")
RELAY = "https://relay.example.com"
RELAY_TOKEN = "relay-secret-DO_NOT_LEAK"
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


def changes(rep: dict[str, Any], provider: str) -> list[tuple[str, str]]:
    pp = next((p for p in rep["providers"] if p["name"] == provider), {"changes": []})
    return [(c["action"], c["resource"]) for c in pp["changes"]]


def actions(rep: dict[str, Any], provider: str, action: str) -> list[str]:
    return [r for a, r in changes(rep, provider) if a == action]


STACK = {
    "version": 1,
    "name": "plan-demo",
    "providers": {
        "errors": {"provider": "sentry", "project": "mono", "tag_key": "component", "team": "backend"},
        "notify": {"provider": "feishu", "relay_url": RELAY},
    },
    "services": [
        {"name": "api", "tier": "critical", "level": "L1", "probes": {"readiness": "https://api.example.com/readyz"}},
        {"name": "jobs", "kind": "worker", "tier": "standard", "level": "L1", "heartbeats": [{"name": "jobs-tick", "max_age": "15m"}]},
    ],
}


def main() -> int:
    print("\n[plan] keel-stack plan / apply (mocked Sentry + Feishu)")
    state = mv.MockState()
    srv, base = mv.start(state)
    try:
        with tempfile.TemporaryDirectory(prefix="keel-plan-") as td:
            tdir = pathlib.Path(td)
            (tdir / "stack.yml").write_text(yaml.safe_dump(STACK), encoding="utf-8")
            clean = {k: v for k, v in os.environ.items() if not k.startswith(("SENTRY_", "BETTERSTACK_", "ALERT_", "FEISHU_", "MY_"))}
            env = {**clean, "SENTRY_URL": base, "SENTRY_AUTH_TOKEN": mv.SENTRY_TOKEN, "SENTRY_ORG": "acme",
                   "ALERT_RELAY_WEBHOOK_TOKEN": RELAY_TOKEN, "ALERT_WEBHOOK_URL": FEISHU_URL}

            def run(*args: str, e: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                return subprocess.run([CLI, *args], cwd=str(tdir), env=e or env, capture_output=True, text=True, stdin=subprocess.DEVNULL)

            # --- no credentials: plan lists what it would check, calls nothing
            calls = len(state.calls)
            p = run("plan", "--json", e=clean)
            rep = json.loads(p.stdout)
            check(
                "no credentials: Sentry blocked (variables named) + items to verify; Feishu says which webhook to set; exit 0; no API calls",
                p.returncode == 0 and actions(rep, "sentry", "blocked") == ["凭据"] and len(actions(rep, "sentry", "unknown")) == 4
                and "SENTRY_AUTH_TOKEN" in rep["providers"][0]["changes"][0]["detail"]
                and [a for a, _ in changes(rep, "feishu")] == ["manual", "manual"] and len(state.calls) == calls,
                p.stdout[:800] + p.stderr,
            )
            check("no credentials: --fail-on drift exits 1 (state unknown)", run("plan", "--fail-on", "drift", e=clean).returncode == 1)

            # --- with credentials: missing project -> create; webhook; one tagged rule per service
            p = run("plan", "--json")
            rep = json.loads(p.stdout)
            check(
                "plan: create project (team backend), enable webhook, one rule per service tag; nothing written",
                actions(rep, "sentry", "create") == ["Sentry 项目 acme/mono", "告警规则「keel-stack: new issue -> notify [component=api]」", "告警规则「keel-stack: new issue -> notify [component=jobs]」"]
                and actions(rep, "sentry", "update") == ["WebHooks 插件 → alert-relay"] and state.writes() == [],
                json.dumps(changes(rep, "sentry"), ensure_ascii=False),
            )
            check("plan: Feishu routes ok via ALERT_WEBHOOK_URL (critical p0_prod, standard p1_ops)", actions(rep, "feishu", "ok") == ["路由 p0_prod 的飞书机器人", "路由 p1_ops 的飞书机器人"], json.dumps(changes(rep, "feishu"), ensure_ascii=False))
            check("plan: the app-side step (set SENTRY_DSN) is a manual item, not drift", actions(rep, "sentry", "manual") == ["应用接入 Sentry SDK"], str(changes(rep, "sentry")))
            check("plan: checkup levels are included", [lv["name"] for lv in rep["levels"]] == ["api", "jobs"], str(rep["levels"]))
            check("plan --fail-on drift exits 1 with pending changes", run("plan", "--fail-on", "drift").returncode == 1)
            txt = run("plan").stdout
            check("plan text: Chinese, labelled actions, apply hint", "+ 新建" in txt and "~ 修改" in txt and "keel-stack apply" in txt, txt[:600])

            # --- apply needs confirmation
            p = run("apply")
            check("apply without --yes in a non-interactive shell: refuses, writes nothing, exit 1", p.returncode == 1 and state.writes() == [] and "--yes" in p.stderr, p.stderr)

            p = run("apply", "--yes", "--json")
            rep = json.loads(p.stdout)
            rules = state.sentry_rules.get("mono", [])
            urls = state.sentry_plugins.get("mono", {}).get("config", [{}])[0].get("value", "")
            check(
                "apply --yes: project created, webhook -> relay?token, two filtered rules",
                p.returncode == 0 and "mono" in state.sentry_projects and urls == f"{RELAY}/webhook/sentry?token={RELAY_TOKEN}"
                and sorted(r["filters"][0]["value"] for r in rules) == ["api", "jobs"]
                and all(r["result"] == "done" for r in rep["applied"]),
                p.stdout[:800] + p.stderr,
            )
            writes = len(state.writes())
            p = run("apply", "--yes")
            check("idempotent: a second apply has nothing to do and writes nothing", p.returncode == 0 and "没有要执行的改动" in p.stdout and len(state.writes()) == writes, p.stdout[-300:])
            p = run("plan", "--fail-on", "drift", "--json")
            check("after apply: plan --fail-on drift exits 0 (manual items are not drift)", p.returncode == 0 and not json.loads(p.stdout)["drift"], p.stdout[:600])

            # --- managed-by marker: hand-made rules are never touched; keel-stack rules are
            state.sentry_rules["mono"].append({"id": "9001", "name": "on-call escalation (hand-made)", "actions": [{"id": mv.WEBHOOK_ACTION, "service": "webhooks"}], "filters": []})
            state.sentry_rules["mono"].append({"id": "9002", "name": "keel-stack: new issue -> notify [component=gone]", "actions": [{"id": mv.WEBHOOK_ACTION, "service": "webhooks"}],
                                               "filters": [{"id": "sentry.rules.filters.tagged_event.TaggedEventFilter", "key": "component", "match": "eq", "value": "gone"}]})
            api_rule = next(r for r in state.sentry_rules["mono"] if r.get("filters") and r["filters"][0]["value"] == "api")
            api_rule["filters"][0]["value"] = "API-typo"  # drifted by hand
            rep = json.loads(run("plan", "--json").stdout)
            check(
                "drifted keel-stack rule -> update; no-longer-declared keel-stack rule -> orphan (needs --prune); hand-made rule not listed",
                actions(rep, "sentry", "update") == ["告警规则「keel-stack: new issue -> notify [component=api]」"]
                and actions(rep, "sentry", "orphan") == ["告警规则「keel-stack: new issue -> notify [component=gone]」"]
                and not any("hand-made" in r for _, r in changes(rep, "sentry")),
                json.dumps(changes(rep, "sentry"), ensure_ascii=False),
            )
            p = run("apply", "--yes", "--prune")
            names = sorted(r["name"] for r in state.sentry_rules["mono"])
            fixed = next(r for r in state.sentry_rules["mono"] if r["name"].endswith("[component=api]"))
            check(
                "apply --prune: deletes only the keel-stack orphan, fixes the drifted rule, keeps the hand-made one",
                p.returncode == 0 and "keel-stack: new issue -> notify [component=gone]" not in names
                and "on-call escalation (hand-made)" in names and fixed["filters"][0]["value"] == "api"
                and any(c[0] == "DELETE" and c[1].endswith("/rules/9002/") for c in state.calls)
                and not any(c[0] == "DELETE" and "9001" in c[1] for c in state.calls),
                str(names) + p.stdout[-400:],
            )

            # --- filters
            rep = json.loads(run("plan", "--json", "--provider", "feishu").stdout)
            check("--provider feishu: only the Feishu plugin", [p_["name"] for p_ in rep["providers"]] == ["feishu"])
            rep = json.loads(run("plan", "--json", "--service", "jobs").stdout)
            check("--service jobs: only jobs' Feishu route (p1_ops)", actions(rep, "feishu", "ok") == ["路由 p1_ops 的飞书机器人"], json.dumps(rep["providers"], ensure_ascii=False)[:400])
            check("--service unknown exits 2", run("plan", "--service", "nope").returncode == 2)

            # --- ${VAR} credential references, values from .env
            stack2 = json.loads(json.dumps(STACK))
            stack2["credentials"] = {"sentry": {"token": "${MY_SENTRY_TOKEN}", "org": "${MY_SENTRY_ORG}"}}
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack2), encoding="utf-8")
            (tdir / ".env").write_text(f"MY_SENTRY_TOKEN={mv.SENTRY_TOKEN}\nMY_SENTRY_ORG=acme\n", encoding="utf-8")
            e2 = {k: v for k, v in env.items() if k not in ("SENTRY_AUTH_TOKEN", "SENTRY_ORG")}
            rep = json.loads(run("plan", "--json", e=e2).stdout)
            check("credentials: ${MY_SENTRY_TOKEN} / ${MY_SENTRY_ORG} resolved from .env", actions(rep, "sentry", "ok")[:1] == ["Sentry 项目 acme/mono"] and not actions(rep, "sentry", "blocked"), json.dumps(changes(rep, "sentry"), ensure_ascii=False)[:400])
            (tdir / ".env").unlink()
            rep = json.loads(run("plan", "--json", e=e2).stdout)
            check("credentials: hints name the referenced variable", "MY_SENTRY_TOKEN" in rep["providers"][0]["changes"][0]["detail"], rep["providers"][0]["changes"][0]["detail"])
            stack2["credentials"] = {"sentry": {"token": "sntrys_literal_secret"}}
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack2), encoding="utf-8")
            p = run("plan", e=e2)
            check("credentials: a literal secret in stack.yml is rejected by the schema", p.returncode == 2 and "credentials" in p.stderr, p.stderr[:300])
            (tdir / "stack.yml").write_text(yaml.safe_dump(STACK), encoding="utf-8")

            # --- setup sentry-feishu is now plan/apply --provider sentry
            p = run("setup", "sentry-feishu")
            check("setup sentry-feishu (deprecated): hint on stderr, plan for Sentry only", "keel-stack apply --provider sentry" in p.stderr and "sentry" in p.stdout and "飞书（告警通知）" not in p.stdout, p.stderr + p.stdout[:300])
            p = run("setup", "sentry-feishu", e=clean)
            check("setup without credentials: exit 1 (blocked), as before", p.returncode == 1)

            # --- untagged shared project, existing webhook kept, missing team / relay_url
            state.add_project("billing", "41")
            state.sentry_plugins["billing"] = {"enabled": True, "config": [{"name": "urls", "value": "https://ci.example.com/hook"}]}
            stack3 = {
                "version": 1, "providers": {"errors": {"provider": "sentry", "project": "billing"}, "notify": {"provider": "feishu", "relay_url": RELAY}},
                "services": [{"name": n, "tier": "standard", "probes": {"readiness": f"https://{n}.example.com/"}} for n in ("pay", "invoice")]
                + [{"name": "orphan", "tier": "standard", "probes": {"readiness": "https://o.example.com/"}, "providers": {"errors": {"provider": "sentry", "project": "orphan-proj"}}}],
            }
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack3), encoding="utf-8")
            rep = json.loads(run("plan", "--json").stdout)
            check(
                "shared project without a tag: one rule for the project; missing project without a team is blocked (SENTRY_TEAM named)",
                actions(rep, "sentry", "create") == ["告警规则「keel-stack: new issue -> notify」"]
                and actions(rep, "sentry", "blocked") == ["Sentry 项目 acme/orphan-proj"]
                and "SENTRY_TEAM" in json.dumps(rep, ensure_ascii=False),
                json.dumps(changes(rep, "sentry"), ensure_ascii=False),
            )
            p = run("apply", "--yes", "--provider", "sentry")
            urls = state.sentry_plugins["billing"]["config"][0]["value"].split("\n")
            check(
                "apply keeps webhook URLs it did not add; exits 1 because one project stayed blocked",
                p.returncode == 1 and urls == ["https://ci.example.com/hook", f"{RELAY}/webhook/sentry?token={RELAY_TOKEN}"]
                and len(state.sentry_rules["billing"]) == 1,
                str(urls) + p.stdout[-300:],
            )
            stack3["providers"]["notify"].pop("relay_url")
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack3), encoding="utf-8")
            rep = json.loads(run("plan", "--json").stdout)
            check("no relay_url: the webhook step is blocked with the providers.notify.relay_url hint", "WebHooks 插件 → alert-relay" in actions(rep, "sentry", "blocked") and "relay_url" in json.dumps(rep, ensure_ascii=False))
            (tdir / "stack.yml").write_text(yaml.safe_dump(STACK), encoding="utf-8")

            outs = "".join(run(*a).stdout for a in (("plan",), ("plan", "--json"), ("apply", "--yes")))
            check("no credential, relay token or webhook URL is ever printed", all(x not in outs for x in (mv.SENTRY_TOKEN, RELAY_TOKEN, FEISHU_URL)))
    finally:
        srv.shutdown()
        srv.server_close()

    print(f"\nPlan summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
