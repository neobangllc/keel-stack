#!/usr/bin/env python3
"""Tests for `keel-stack verify` and alert-relay's Sentry path (mocked providers, real relay)."""
from __future__ import annotations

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
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT / "services" / "alert-relay"))

import app as relay_app  # noqa: E402
import mock_vendors as mv  # noqa: E402

CLI = str(REPO_ROOT / "bin" / "keel-stack")
RELAY_TOKEN = "relay-shared-secret-DO_NOT_LEAK"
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


def post(url: str, body: dict[str, Any]) -> int:
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as exc:
        return exc.code


def main() -> int:
    print("\n[verify] keel-stack verify + alert-relay /webhook/sentry (mocked providers)")
    state = mv.MockState()
    srv, base = mv.start(state)
    feishu_url = f"{base}/open-apis/bot/v2/hook/0000-test"

    # Real alert-relay, in process, delivering to the mocked Feishu webhook.
    for k in ("ALERT_WEBHOOK_P0_PROD", "ALERT_WEBHOOK_P1_OPS"):
        os.environ[k] = feishu_url
    os.environ["ALERT_RELAY_WEBHOOK_TOKEN"] = RELAY_TOKEN
    relay_cfg = {**relay_app.load_config(), "provider": "feishu", "retry_delay_seconds": 0.01, "service_runbooks": {"billing-api": "https://docs.example.com/rb"}}
    relay = http.server.ThreadingHTTPServer(("127.0.0.1", 0), relay_app.make_handler(relay_cfg))
    os.environ.pop("ALERT_RELAY_WEBHOOK_TOKEN", None)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    relay_url = f"http://127.0.0.1:{relay.server_address[1]}"

    try:
        # --- alert-relay Sentry endpoint on its own --------------------------
        sentry_payload = {
            "id": "1", "project_slug": "billing-api", "level": "fatal", "culprit": "app.charge", "message": "boom",
            "url": "https://sentry.example.com/issues/1/", "event": {"event_id": "e" * 32, "title": "ZeroDivisionError", "tags": [["environment", "prod"]]},
        }
        check("relay /webhook/sentry without token -> 401 (token configured)", post(f"{relay_url}/webhook/sentry", sentry_payload) == 401)
        check("relay /webhook/sentry with wrong ?token -> 401", post(f"{relay_url}/webhook/sentry?token=wrong", sentry_payload) == 401)
        state.feishu_messages.clear()
        code = post(f"{relay_url}/webhook/sentry?token={RELAY_TOKEN}", sentry_payload)
        card = state.feishu_messages[-1] if state.feishu_messages else {}
        header = ((card.get("card") or {}).get("header") or {})
        buttons = [a["text"]["content"] for e in (card.get("card") or {}).get("elements", []) if e.get("tag") == "action" for a in e["actions"]]
        check(
            "relay turns a Sentry issue into a Feishu card: fatal -> P0 red, Sentry Issue + Runbook buttons",
            code == 200 and header.get("template") == "red" and "[P0] [billing-api] Sentry: ZeroDivisionError" in header["title"]["content"]
            and buttons[:1] == ["Sentry Issue"] and "Runbook" in buttons,
            json.dumps(card, ensure_ascii=False)[:400],
        )
        import contextlib
        import io

        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            post(f"{relay_url}/webhook/sentry?token={RELAY_TOKEN}", sentry_payload)
        check("relay access log redacts ?token=", RELAY_TOKEN not in buf.getvalue() and "token=***" in buf.getvalue(), buf.getvalue()[:300])
        with urllib.request.urlopen(f"{relay_url}/verify/sentry/{'e' * 32}?token={RELAY_TOKEN}", timeout=5) as r:
            seen = json.loads(r.read())
        check("relay /verify/sentry/<event_id> reports received + delivered", seen.get("received") is True and seen.get("delivered") is True, str(seen))

        # --- keel-stack verify ------------------------------------------------
        hook = f"{relay_url}/webhook/sentry?token={RELAY_TOKEN}"
        state.add_project("billing-api", "11", first_event=True, with_alert_path=hook)
        state.monitors = [
            {**mv.monitor("https://billing.example.com/healthz"), "attributes": {"url": "https://billing.example.com/healthz", "status": "up"}},
            {**mv.monitor("https://billing.example.com/readyz"), "attributes": {"url": "https://billing.example.com/readyz", "status": "up"}},
        ]
        with tempfile.TemporaryDirectory(prefix="keel-verify-") as td:
            tdir = pathlib.Path(td)
            stack = yaml.safe_load((REPO_ROOT / "examples" / "startup.stack.yml").read_text(encoding="utf-8"))
            stack["providers"]["notify"]["relay_url"] = relay_url
            stack["services"] = [
                {
                    "name": "billing-api", "tier": "critical", "level": "L1",
                    "probes": {"liveness": "https://billing.example.com/healthz", "readiness": "https://billing.example.com/readyz"},
                }
            ]
            (tdir / "stack.yml").write_text(yaml.safe_dump(stack), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith(("SENTRY_", "BETTERSTACK_", "ALERT_WEBHOOK", "FEISHU_"))}
            env.update(
                {
                    "SENTRY_URL": base, "SENTRY_AUTH_TOKEN": mv.SENTRY_TOKEN, "SENTRY_ORG": "acme",
                    "BETTERSTACK_API_URL": base, "BETTERSTACK_API_TOKEN": mv.BETTERSTACK_TOKEN,
                    "ALERT_WEBHOOK_P0_PROD": feishu_url, "ALERT_RELAY_WEBHOOK_TOKEN": RELAY_TOKEN,
                    "KEEL_VERIFY_POLL_SECONDS": "0.1",
                }
            )

            def run(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run([CLI, "verify", *args], cwd=str(tdir), env=env, capture_output=True, text=True)

            calls_before, msgs_before = len(state.writes()), len(state.feishu_messages)
            dry = run("--json")
            rep = json.loads(dry.stdout)
            check(
                "dry-run (no --yes) only plans: nothing sent to Sentry, Better Stack or Feishu",
                rep["dry_run"] and len(state.writes()) == calls_before and len(state.feishu_messages) == msgs_before
                and all(s["status"] in ("planned", "ok") for r in rep["results"] for s in r["steps"]),
                dry.stdout[:500],
            )

            p = run("--yes", "--capability", "notify", "--json")
            rep = json.loads(p.stdout)
            steps = rep["results"][0]["steps"]
            check(
                "verify notify --yes: test card delivered (Feishu code=0) + manual 'see it in the group' step",
                p.returncode == 0 and steps[0]["status"] == "ok" and steps[1]["status"] == "manual"
                and rep["marker"] in state.feishu_messages[-1]["card"]["header"]["title"]["content"],
                p.stdout[:500],
            )

            state.feishu_messages.clear()
            p = run("--yes", "--capability", "errors", "--timeout", "10", "--json")
            rep = json.loads(p.stdout)
            st = {s["name"]: s["status"] for s in rep["results"][0]["steps"]}
            check(
                "verify errors --yes: event sent, found in Sentry, relay received and delivered it to Feishu",
                p.returncode == 0 and st.get("发送测试错误") == "ok" and st.get("Sentry 处理完成") == "ok"
                and st.get("告警规则 → alert-relay → 飞书") == "ok",
                p.stdout[:800],
            )
            check(
                "the Feishu card for the test error came through the relay's Sentry path",
                any("Sentry: keel-stack verify billing-api" in m["card"]["header"]["title"]["content"] for m in state.feishu_messages),
            )

            state.sentry_rules["billing-api"] = []  # break the alert path
            p = run("--yes", "--capability", "errors", "--timeout", "1", "--json")
            rep = json.loads(p.stdout)
            failed = [s for s in rep["results"][0]["steps"] if s["status"] == "failed"]
            check(
                "broken alert rule: verify reports the relay never got the alert, exit 1, points at doctor",
                p.returncode == 1 and failed and "keel-stack doctor" in failed[0]["detail"],
                p.stdout[:800],
            )

            p = run("--yes", "--capability", "uptime", "--hold", "0", "--json")
            rep = json.loads(p.stdout)
            inc = list(state.incidents.values())
            check(
                "verify uptime --yes: monitors up, test incident created and auto-resolved, manual confirmation step",
                p.returncode == 0 and len(inc) == 1 and inc[0]["attributes"]["resolved_at"] == "now"
                and rep["results"][0]["steps"][-1]["status"] == "manual",
                p.stdout[:600],
            )

            txt = run()
            check("human output is Chinese and dry-run by default", "dry-run" in txt.stdout and "计划" in txt.stdout)

            # Preview without any credentials: show the plan and what to set first, not a wall of failures.
            env_nc = {k: v for k, v in env.items() if not k.startswith(("SENTRY_", "BETTERSTACK_", "ALERT_WEBHOOK", "ALERT_RELAY"))}
            calls_before, msgs_before = len(state.calls), len(state.feishu_messages)
            p_nc = subprocess.run([CLI, "verify", "--json"], cwd=str(tdir), env=env_nc, capture_output=True, text=True)
            rep = json.loads(p_nc.stdout)
            by = {r["capability"]: [(s["name"], s["status"]) for s in r["steps"]] for r in rep["results"]}
            check(
                "dry-run without credentials: exit 0, each capability lists a ⛔ prerequisite and then its planned steps",
                p_nc.returncode == 0 and rep["blocked"] and not rep["failed"]
                and all(steps[0][1] == "blocked" and any(st == "planned" for _, st in steps[1:]) for steps in by.values())
                and [n for n, st in by["uptime"] if st == "planned"] == ["监控 liveness", "监控 readiness", "测试事件"],
                json.dumps(by, ensure_ascii=False)[:600],
            )
            check("dry-run without credentials calls nothing", len(state.calls) == calls_before and len(state.feishu_messages) == msgs_before)
            txt_nc = subprocess.run([CLI, "verify"], cwd=str(tdir), env=env_nc, capture_output=True, text=True).stdout
            check("dry-run without credentials: text tells to set the ⛔ items before --yes", "⛔ 执行前需要" in txt_nc and "再加 --yes" in txt_nc, txt_nc[-300:])
            p_nc = subprocess.run([CLI, "verify", "--yes", "--capability", "notify", "--json"], cwd=str(tdir), env=env_nc, capture_output=True, text=True)
            rep = json.loads(p_nc.stdout)
            check(
                "--yes without credentials: the missing prerequisite is a failure, exit 1, nothing sent",
                p_nc.returncode == 1 and rep["results"][0]["steps"] == [{"name": "飞书 webhook", "status": "failed", "detail": "ALERT_WEBHOOK_P0_PROD 未设置"}]
                and len(state.feishu_messages) == msgs_before,
                p_nc.stdout[:400],
            )
            outs = "".join(x for x in (dry.stdout, dry.stderr, txt.stdout, p.stdout, p.stderr))
            check(
                "no credentials, relay token or webhook URL in output",
                all(sec not in outs for sec in (mv.SENTRY_TOKEN, mv.BETTERSTACK_TOKEN, RELAY_TOKEN, feishu_url)),
            )
    finally:
        relay.shutdown()
        relay.server_close()
        srv.shutdown()
        srv.server_close()
        for k in ("ALERT_WEBHOOK_P0_PROD", "ALERT_WEBHOOK_P1_OPS"):
            os.environ.pop(k, None)

    print(f"\nVerify summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
