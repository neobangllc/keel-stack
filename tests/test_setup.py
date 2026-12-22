#!/usr/bin/env python3
"""Tests for `keel-stack setup sentry-feishu` against a mocked Sentry (no external calls)."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tests"))

import mock_vendors as mv  # noqa: E402

CLI = str(REPO_ROOT / "bin" / "keel-stack")
RELAY = "https://relay.example.com"
RELAY_TOKEN = "relay-secret-DO_NOT_LEAK"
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


def main() -> int:
    print("\n[setup] keel-stack setup sentry-feishu (mocked Sentry)")
    state = mv.MockState()
    srv, base = mv.start(state)
    try:
        state.add_project("billing-api", "11")
        state.sentry_plugins["billing-api"] = {"enabled": True, "config": [{"name": "urls", "value": "https://ci.example.com/hook"}]}
        with tempfile.TemporaryDirectory(prefix="keel-setup-") as td:
            tdir = pathlib.Path(td)
            stack = {
                "version": 1,
                "presets": ["minimal"],
                "providers": {"errors": "sentry", "notify": {"provider": "feishu", "relay_url": RELAY}},
                "services": [
                    {"name": "billing-api", "tier": "critical"},
                    {"name": "web", "tier": "standard", "providers": {"errors": {"provider": "sentry", "team": "backend"}}},
                    {"name": "legacy", "tier": "standard", "providers": {"errors": "keel-stack"}},
                ],
            }
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("SENTRY_", "ALERT_RELAY"))}
            env.update({"SENTRY_URL": base, "SENTRY_AUTH_TOKEN": mv.SENTRY_TOKEN, "SENTRY_ORG": "acme", "ALERT_RELAY_WEBHOOK_TOKEN": RELAY_TOKEN})

            def run(*args: str, e: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                return subprocess.run([CLI, "setup", "sentry-feishu", *args], cwd=str(tdir), env=e or env, capture_output=True, text=True)

            dry = run("--json")
            rep = json.loads(dry.stdout)
            names = [r["service"] for r in rep["results"]]
            acts = {r["service"]: {a["name"]: a["status"] for a in r["actions"]} for r in rep["results"]}
            check("only services with errors: sentry are handled (legacy keel-stack skipped)", names == ["billing-api", "web"], str(names))
            check("dry-run is the default and changes nothing at Sentry", not rep["apply"] and state.writes() == [], str(state.writes()))
            check(
                "plan: billing-api exists -> webhook + rule planned; web -> create project in team backend",
                acts["billing-api"] == {"Sentry 项目": "exists", "Webhook → alert-relay": "planned", "新 issue 告警规则": "planned"}
                and acts["web"]["创建 Sentry 项目"] == "planned",
                json.dumps(acts, ensure_ascii=False),
            )

            p = run("--apply", "--json")
            rep = json.loads(p.stdout)
            acts = {r["service"]: {a["name"]: a["status"] for a in r["actions"]} for r in rep["results"]}
            plugin = state.sentry_plugins["billing-api"]
            urls = plugin["config"][0]["value"].split("\n")
            check(
                "--apply: webhook enabled -> <relay>/webhook/sentry?token=..., existing webhook URL kept",
                p.returncode == 0 and plugin["enabled"] and urls[0] == "https://ci.example.com/hook"
                and urls[1] == f"{RELAY}/webhook/sentry?token={RELAY_TOKEN}",
                str(urls),
            )
            rule = state.sentry_rules["billing-api"][-1] if state.sentry_rules["billing-api"] else {}
            check(
                "--apply: new-issue rule created (FirstSeenEvent -> NotifyEventService webhooks)",
                rule.get("conditions") == [{"id": "sentry.rules.conditions.first_seen_event.FirstSeenEventCondition"}]
                and rule.get("actions") == [{"id": mv.WEBHOOK_ACTION, "service": "webhooks"}],
                json.dumps(rule),
            )
            check(
                "--apply: web project created in team backend, then wired",
                "web" in state.sentry_projects and acts["web"]["创建 Sentry 项目"] == "done"
                and state.sentry_plugins["web"]["enabled"] and len(state.sentry_rules["web"]) == 1,
                json.dumps(acts, ensure_ascii=False),
            )

            writes = len(state.writes())
            again = run("--json")
            rep2 = json.loads(again.stdout)
            check(
                "idempotent: re-run plans nothing and writes nothing",
                all(a["status"] == "exists" for r in rep2["results"] for a in r["actions"]) and len(state.writes()) == writes,
                again.stdout[:600],
            )
            run("--apply")
            check("idempotent: re-run with --apply still writes nothing", len(state.writes()) == writes)

            env_nt = dict(env)
            env_nt.pop("SENTRY_TEAM", None)
            stack["services"].append({"name": "orphan", "tier": "standard"})
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack), encoding="utf-8")
            p = run("--service", "orphan", "--json", e=env_nt)
            r = json.loads(p.stdout)["results"][0]
            check("missing project without a team -> blocked with a hint, exit 1", p.returncode == 1 and r["actions"][-1]["status"] == "blocked" and "SENTRY_TEAM" in r["actions"][-1]["detail"])

            env_nc = {k: v for k, v in env.items() if k != "SENTRY_AUTH_TOKEN"}
            p = run("--service", "billing-api", "--json", e=env_nc)
            check("no credentials -> blocked, exit 1", p.returncode == 1 and json.loads(p.stdout)["results"][0]["actions"][0]["status"] == "blocked")

            stack["providers"]["notify"].pop("relay_url")
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack), encoding="utf-8")
            p = run("--service", "billing-api")
            check("no relay_url -> blocked with the providers.notify.relay_url hint", p.returncode == 1 and "relay_url" in p.stdout)

            writes = len(state.writes())
            p = run("--service", "billing-api", "--json", e=env_nc)
            acts = json.loads(p.stdout)["results"][0]["actions"]
            st = [(a["name"], a["status"]) for a in acts]
            check(
                "no credentials AND no relay_url: both blockers reported at once, dry-run still shows the plan, exit 1",
                p.returncode == 1 and st[:2] == [("Sentry 凭据", "blocked"), ("alert-relay 地址", "blocked")]
                and [x for _, x in st[2:]] == ["planned", "planned", "planned"] and "SENTRY_AUTH_TOKEN" in acts[0]["detail"]
                and "SENTRY_ORG" not in acts[0]["detail"],
                json.dumps(st, ensure_ascii=False),
            )
            p = run("--service", "billing-api", "--apply", "--json", e=env_nc)
            acts = json.loads(p.stdout)["results"][0]["actions"]
            check(
                "blocked --apply: only the blockers, no plan, nothing written",
                p.returncode == 1 and [a["status"] for a in acts] == ["blocked", "blocked"] and len(state.writes()) == writes,
                p.stdout[:400],
            )
            stack["providers"]["notify"]["relay_url"] = RELAY

            # Several services sharing one Sentry project (one repo, several programs) are wired once.
            shared = {
                "version": 1, "presets": ["minimal"],
                "providers": {"errors": {"provider": "sentry", "project": "mono"}, "notify": {"provider": "feishu", "relay_url": RELAY}},
                "services": [{"name": n, "tier": "standard"} for n in ("api", "worker-a", "worker-b")],
            }
            state.add_project("mono", "21")
            (tdir / "stack.yml").write_text(yaml.safe_dump(shared), encoding="utf-8")
            p = run("--json")
            rep = json.loads(p.stdout)
            kinds = {r["service"]: [a["status"] for a in r["actions"]] for r in rep["results"]}
            check(
                "shared project: planned once for the first service, the others say 'shared' and are not failures",
                p.returncode == 0 and "planned" in kinds["api"] and kinds["worker-a"] == ["shared"] and kinds["worker-b"] == ["shared"],
                json.dumps(kinds),
            )
            writes = len(state.writes())
            run("--apply")
            check("shared project --apply: webhook enabled once (2 calls) + one rule, not three times", len(state.sentry_rules["mono"]) == 1 and len(state.writes()) - writes == 3, str(state.writes()[writes:]))
            p = run("--service", "worker-b", "--json")
            check("--service on a sharing service wires it directly (already done -> exists)", all(a["status"] == "exists" for a in json.loads(p.stdout)["results"][0]["actions"]), p.stdout[:400])

            # Shared project told apart by a tag: one webhook, but one filtered rule per service.
            shared["providers"]["errors"]["tag_key"] = "component"
            state.add_project("tagged", "22")
            shared["providers"]["errors"]["project"] = "tagged"
            (tdir / "stack.yml").write_text(yaml.safe_dump(shared), encoding="utf-8")
            writes = len(state.writes())
            p = run("--apply", "--json")
            rules = state.sentry_rules["tagged"]
            filters = sorted(r["filters"][0]["value"] for r in rules)
            check(
                "tag_key: one webhook for the project, one new-issue rule per service filtered on component=<service>",
                p.returncode == 0 and filters == ["api", "worker-a", "worker-b"]
                and all(r["filters"][0]["key"] == "component" and r["filters"][0]["id"].endswith("TaggedEventFilter") for r in rules)
                and [c[0] for c in state.writes()[writes:]].count("PUT") == 1,
                json.dumps(rules)[:500],
            )
            again = run("--json")
            check("tag_key: re-run is idempotent", all(a["status"] in ("exists", "shared") for r in json.loads(again.stdout)["results"] for a in r["actions"]), again.stdout[:500])
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack), encoding="utf-8")

            outs = dry.stdout + p.stdout + again.stdout + run("--apply").stdout
            check("credentials and the relay token are never printed", mv.SENTRY_TOKEN not in outs and RELAY_TOKEN not in outs)
            check("human output is Chinese with a dry-run hint", "dry-run" in run().stdout)
    finally:
        srv.shutdown()
        srv.server_close()

    print(f"\nSetup summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
