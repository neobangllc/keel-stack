#!/usr/bin/env python3
"""Tests for the Better Stack plan/apply plugin (monitors + heartbeats) against a mocked API."""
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
from keel_stack.providers.betterstack import heartbeat_timing  # noqa: E402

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


def bs(rep: dict[str, Any], action: str) -> list[str]:
    pp = next((p for p in rep["providers"] if p["name"] == "betterstack"), {"changes": []})
    return [c["resource"] for c in pp["changes"] if c["action"] == action]


STACK = {
    "version": 1,
    "providers": {"uptime": "betterstack", "heartbeat": "betterstack", "notify": "feishu"},
    "services": [
        {"name": "api", "tier": "critical", "probes": {"liveness": "https://api.example.com/healthz", "readiness": "https://api.example.com/readyz"}},
        {"name": "site", "tier": "best-effort", "probes": {"liveness": "https://www.example.com/"}},
        {"name": "jobs", "kind": "worker", "tier": "standard", "heartbeats": [{"name": "jobs-tick", "max_age": "15m"}, {"name": "nightly", "max_age": "26h"}]},
    ],
}


def main() -> int:
    print("\n[plan-betterstack] Better Stack monitors + heartbeats (mocked)")
    check("heartbeat timing: period + grace = max_age, grace a fifth", heartbeat_timing(900) == (720, 180) and heartbeat_timing(60) == (48, 12))
    state = mv.MockState()
    srv, base = mv.start(state)
    try:
        # A hand-made monitor already covers api liveness; a hand-made heartbeat "nightly" exists.
        state.monitors = [{"id": "hand-1", "type": "monitor", "attributes": {"url": "https://api.example.com/healthz", "pronounceable_name": "API (by hand)", "paused": False, "check_frequency": 30}}]
        state.heartbeats = [{"id": "hand-hb", "type": "heartbeat", "attributes": {"name": "nightly", "paused": False, "status": "up", "period": 86400, "grace": 0}}]
        with tempfile.TemporaryDirectory(prefix="keel-bs-") as td:
            tdir = pathlib.Path(td)
            (tdir / "stack.yml").write_text(yaml.safe_dump(STACK), encoding="utf-8")
            clean = {k: v for k, v in os.environ.items() if not k.startswith(("SENTRY_", "BETTERSTACK_", "ALERT_", "FEISHU_"))}
            env = {**clean, "BETTERSTACK_API_URL": base, "BETTERSTACK_API_TOKEN": mv.BETTERSTACK_TOKEN}

            def run(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run([CLI, *args, "--provider", "betterstack"], cwd=str(tdir), env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)

            p = run("plan", "--json")
            rep = json.loads(p.stdout)
            check(
                "plan: create monitors for uncovered probes and the missing heartbeat; hand-made monitor / heartbeat count as ok",
                bs(rep, "create") == ["拨测 https://api.example.com/readyz", "拨测 https://www.example.com/", "心跳 jobs-tick"]
                and "拨测 https://api.example.com/healthz" in bs(rep, "ok") and "心跳 nightly" in bs(rep, "ok") and state.writes() == [],
                json.dumps(rep["providers"], ensure_ascii=False)[:900],
            )
            check(
                "plan: manual items for the Feishu escalation policy and the new heartbeat's ping URL",
                "Better Stack 告警发到飞书" in bs(rep, "manual") and "心跳 jobs-tick 的上报" in bs(rep, "manual"),
                str(bs(rep, "manual")),
            )
            p = subprocess.run([CLI, "plan", "--json", "--provider", "betterstack"], cwd=str(tdir), env=clean, capture_output=True, text=True)
            rep_nc = json.loads(p.stdout)
            check("no token: blocked + every monitor / heartbeat listed as to-verify", bs(rep_nc, "blocked") == ["凭据"] and len(bs(rep_nc, "unknown")) == 5, json.dumps(rep_nc["providers"], ensure_ascii=False)[:500])

            p = run("apply", "--yes", "--json")
            created = {m["attributes"]["url"]: m["attributes"] for m in state.monitors}
            hb = next((h["attributes"] for h in state.heartbeats if h["attributes"]["name"] == "keel-stack: jobs-tick"), {})
            check(
                "apply: monitors named keel-stack: <service> <probe>, frequency by tier (critical 180s, best-effort 300s)",
                p.returncode == 0 and created["https://api.example.com/readyz"]["pronounceable_name"] == "keel-stack: api readiness"
                and created["https://api.example.com/readyz"]["check_frequency"] == 180
                and created["https://www.example.com/"]["check_frequency"] == 300
                and created["https://api.example.com/readyz"]["monitor_type"] == "status",
                json.dumps(created)[:600] + p.stderr,
            )
            check("apply: heartbeat keel-stack: jobs-tick with period 720 + grace 180 (max_age 15m)", hb.get("period") == 720 and hb.get("grace") == 180, str(hb))
            check("apply: the hand-made monitor and heartbeat were not modified", not any(c[0] in ("PATCH", "DELETE") and ("hand-1" in c[1] or "hand-hb" in c[1]) for c in state.calls))
            writes = len(state.writes())
            p = run("apply", "--yes")
            check("idempotent: second apply writes nothing", p.returncode == 0 and len(state.writes()) == writes and "没有要执行的改动" in p.stdout, p.stdout[-300:])

            # Drift on managed resources is corrected; hand-made drift is only reported.
            mon = next(m for m in state.monitors if m["attributes"]["url"] == "https://www.example.com/")
            mon["attributes"].update({"paused": True, "check_frequency": 60})
            state.monitors[0]["attributes"]["paused"] = True  # hand-made, paused
            rep = json.loads(run("plan", "--json").stdout)
            check(
                "managed monitor paused / wrong interval -> update; paused hand-made monitor -> manual",
                bs(rep, "update") == ["拨测 https://www.example.com/"] and "拨测 https://api.example.com/healthz" in bs(rep, "manual"),
                json.dumps(rep["providers"], ensure_ascii=False)[:700],
            )
            run("apply", "--yes")
            check("apply fixed the managed monitor (unpaused, 300s)", mon["attributes"]["paused"] is False and mon["attributes"]["check_frequency"] == 300, str(mon))

            # No longer declared: orphan without --prune, deleted with --prune; hand-made never deleted.
            stack2 = json.loads(json.dumps(STACK))
            stack2["services"] = [s for s in stack2["services"] if s["name"] != "site"]
            stack2["services"][-1]["heartbeats"] = [{"name": "nightly", "max_age": "26h"}]
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack2), encoding="utf-8")
            rep = json.loads(run("plan", "--json").stdout)
            check(
                "undeclared keel-stack monitor / heartbeat -> orphan (needs --prune), nothing deleted",
                sorted(bs(rep, "orphan")) == ["心跳「keel-stack: jobs-tick」", "拨测监控「keel-stack: site liveness」"] and not bs(rep, "delete"),
                json.dumps(rep["providers"], ensure_ascii=False)[:700],
            )
            run("apply", "--yes", "--prune")
            names = [m["attributes"].get("pronounceable_name") for m in state.monitors] + [h["attributes"]["name"] for h in state.heartbeats]
            check(
                "--prune deletes only the keel-stack resources; hand-made ones stay",
                "keel-stack: site liveness" not in names and "keel-stack: jobs-tick" not in names and "API (by hand)" in names and "nightly" in names,
                str(names),
            )

            # doctor understands keel-stack-named heartbeats
            (tdir / "stack.yml").write_text(yaml.safe_dump(STACK), encoding="utf-8")
            run("apply", "--yes")
            d = subprocess.run([CLI, "doctor", "--json", "--service", "jobs"], cwd=str(tdir), env=env, capture_output=True, text=True)
            hbcap = next(c for c in json.loads(d.stdout)["services"][0]["capabilities"] if c["capability"] == "heartbeat")
            check("doctor: a heartbeat named keel-stack: <name> covers the declared <name>", hbcap["status"] == "ok", json.dumps(hbcap, ensure_ascii=False))
            outs = run("plan").stdout + run("apply", "--yes").stdout
            check("token never printed", mv.BETTERSTACK_TOKEN not in outs)
    finally:
        srv.shutdown()
        srv.server_close()

    print(f"\nBetter Stack plan summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
