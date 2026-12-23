#!/usr/bin/env python3
"""Tests for the service health contract (keel_stack/health)."""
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

from keel_stack.config import resolve_config, validate_against_schema, validate_semantics  # noqa: E402
from keel_stack.health.model import (  # noqa: E402
    HEALTH_SCHEMA_ID,
    HEALTH_SCHEMA_VERSION,
    TIER_DEFAULTS,
    detect_generator,
    discover_health_sources,
    health_files,
    capabilities_for_level,
    required_capabilities,
    sentry_tag,
    load_service_health,
    validate_health_document,
)
from keel_stack.renderers import render_all  # noqa: E402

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


def stack(services: list[dict[str, Any]], presets: list[str] | None = None) -> dict[str, Any]:
    return {"version": 1, "presets": presets or ["minimal"], "services": services}


def resolve(raw: dict[str, Any], base: pathlib.Path = REPO_ROOT) -> tuple[list[dict[str, Any]], list[str]]:
    return load_service_health(resolve_config(raw), base)


def test_contract_model() -> None:
    print("\n[health 1] Health contract: schema, defaults, precedence")
    example = yaml.safe_load((REPO_ROOT / "examples" / "health" / "billing-api.health.yml").read_text(encoding="utf-8"))
    check("example health.yml validates against health.schema.json", validate_health_document(example) == [])

    bad = {"version": 1, "service": {"name": "x", "tier": "gold", "slo": {"objectives": {"errors": {"target": 99.9}}}}}
    errs = validate_health_document(bad)
    check("schema rejects unknown tier and percent-style target", any("tier" in e for e in errs) and any("target" in e for e in errs), str(errs))

    ex_raw = yaml.safe_load((REPO_ROOT / "examples" / "service-health.stack.yml").read_text(encoding="utf-8"))
    check("examples/service-health.stack.yml passes stack schema", validate_against_schema(ex_raw) == [])
    svcs, errs = resolve(ex_raw, REPO_ROOT / "examples")
    by = {s["name"]: s for s in svcs}
    check("only managed services are resolved (legacy-admin skipped)", errs == [] and sorted(by) == ["billing-api", "checkout-api", "marketing-site"], f"{errs} {sorted(by)}")

    b = by["billing-api"]
    check(
        "health_file: critical tier defaults + file override (latency 0.25s) + OTel identity",
        b["slo"]["objectives"]["availability"]["target"] == 0.999
        and b["slo"]["objectives"]["latency"] == {"target": 0.99, "op": "lte", "value": 0.25}
        and b["namespace"] == "payments"
        and b["source"] == "health_file:health/billing-api.health.yml",
        json.dumps(b["slo"]),
    )
    check(
        "dependency defaults: target from tier, explicit target kept, probe optional",
        b["dependencies"][0]["target"] == TIER_DEFAULTS["critical"]["dependency"]["target"]
        and b["dependencies"][1]["target"] == 0.99
        and b["dependencies"][1]["probe"] == "",
    )
    check("heartbeat max_age parsed to seconds", b["heartbeats"][0]["max_age_seconds"] == 26 * 3600)
    check("default time window is 30d rolling (OpenSLO timeWindow)", b["slo"]["timeWindow"] == {"duration": "30d", "isRolling": True})
    c = by["checkout-api"]
    check(
        "inline declaration: standard defaults + errors override + default level L1",
        c["slo"]["objectives"]["errors"]["target"] == 0.998
        and c["slo"]["objectives"]["availability"]["target"] == 0.995
        and c["slo"]["objectives"]["latency"]["value"] == 1.0
        and c["level"] == "L1",
    )

    with tempfile.TemporaryDirectory() as td:
        tdir = pathlib.Path(td)
        (tdir / "svc.health.yml").write_text(
            yaml.safe_dump({"version": 1, "service": {"name": "api", "tier": "critical", "owner": "from-file"}}),
            encoding="utf-8",
        )
        raw = stack(
            [
                {
                    "name": "api",
                    "health_file": "svc.health.yml",
                    "tier": "best-effort",
                    "owner": "from-stack",
                    "runbook_url": "https://docs.example.com/rb",
                    "health_url": "https://api.example.com/healthz",
                }
            ]
        )
        svcs, errs = resolve(raw, tdir)
        s = svcs[0] if svcs else {}
        check(
            "precedence: health.yml wins; stack.yml fills gaps; legacy fields map onto the contract",
            not errs and s["tier"] == "critical" and s["owner"] == "from-file"
            and s["runbook"] == "https://docs.example.com/rb"
            and s["probes"] == {"liveness": "https://api.example.com/healthz"},
            f"{errs} {s}",
        )
        raw_mismatch = stack([{"name": "other", "health_file": "svc.health.yml"}])
        _, errs = resolve(raw_mismatch, tdir)
        check("health.yml service.name must match stack.yml name", any("does not match" in e for e in errs), str(errs))
        _, errs = resolve(stack([{"name": "api", "health_file": "missing.yml"}]), tdir)
        check("missing health_file is an error", any("file not found" in e for e in errs), str(errs))
        sem_errs, _ = validate_semantics(resolve_config(stack([{"name": "api", "health_file": "missing.yml"}])), tdir)
        check("validate_semantics surfaces health errors (sync/check fail)", any("health:" in e for e in sem_errs), str(sem_errs))

    _, errs = resolve(stack([{"name": "p", "tier": "standard", "level": "L0"}]))
    check("L0 without any probe is rejected", any("L0 needs at least one probe" in e for e in errs), str(errs))
    _, errs = resolve(stack([{"name": "w", "tier": "standard", "slo": {"timeWindow": {"duration": "1d"}}}]))
    check("time window shorter than the 3d burn-rate lookback is rejected", any("at least 3d" in e for e in errs), str(errs))
    _, errs = resolve(
        stack([{"name": "d", "tier": "standard", "dependencies": [{"name": "db"}, {"name": "db"}]}])
    )
    check("duplicate dependency names rejected", any("dependency names must be unique" in e for e in errs), str(errs))

    legacy = stack([{"name": "legacy", "health_url": "https://x.example.com/healthz", "slo": {"p95_ms": 300}}])
    check("legacy slo.p95_ms still passes the stack schema", validate_against_schema(legacy) == [])
    check("unmanaged legacy service renders no health catalog", "health/catalog.json" not in render_all(resolve_config(legacy), REPO_ROOT)[0])

    # stack.yml services[] must accept exactly the health.yml contract fields
    hs = json.loads((REPO_ROOT / ".keel-stack" / "health.schema.json").read_text(encoding="utf-8"))
    ss = json.loads((REPO_ROOT / ".keel-stack" / "schema.json").read_text(encoding="utf-8"))
    contract = hs["properties"]["service"]["properties"]
    inline = ss["properties"]["services"]["items"]["properties"]
    mismatched = [
        k for k, v in contract.items()
        if k not in ("name", "slo", "alert_route") and inline.get(k) != v
    ] + [k for k, v in contract["slo"]["properties"].items() if inline["slo"]["properties"].get(k) != v]
    check("stack.yml services[] schema mirrors health.schema.json contract fields", not mismatched, str(mismatched))


def test_catalog_render() -> None:
    print("\n[health 2] Rendered health catalog")
    raw = yaml.safe_load((REPO_ROOT / "examples" / "service-health.stack.yml").read_text(encoding="utf-8"))
    files, _ = render_all(resolve_config(raw), REPO_ROOT / "examples")
    cat = json.loads(files.get("health/catalog.json", "{}"))
    check(
        "generated/health/catalog.json lists the 3 managed services with resolved SLOs",
        [s["name"] for s in cat.get("services", [])] == ["billing-api", "marketing-site", "checkout-api"]
        and cat["services"][0]["slo"]["budgetingMethod"] == "Occurrences",
    )


def test_providers() -> None:
    print("\n[health 3] Capability providers")
    raw = yaml.safe_load((REPO_ROOT / "examples" / "startup.stack.yml").read_text(encoding="utf-8"))
    check("examples/startup.stack.yml passes stack schema (top-level providers)", validate_against_schema(raw) == [])
    svcs, errs = resolve(raw, REPO_ROOT / "examples")
    by = {s["name"]: s for s in svcs}
    b, w = by["billing-api"]["providers"], by["web"]["providers"]
    check(
        "health.yml providers declared; sentry project defaults to service name; notify route set",
        not errs and b["errors"] == {"provider": "sentry", "project": "billing-api", "source": "declared"}
        and b["notify"]["route"] == "p0_prod" and b["uptime"]["provider"] == "betterstack",
        json.dumps(b),
    )
    check(
        "stack-wide defaults apply to inline services; same-provider defaults merge options (relay_url)",
        w["errors"]["source"] == "stack-default" and w["errors"]["project"] == "web"
        and w["notify"]["relay_url"] == "https://relay.example.com" and b["notify"]["relay_url"] == "https://relay.example.com",
        json.dumps(w),
    )
    legacy, _ = resolve(stack([{"name": "s", "tier": "standard", "probes": {"liveness": "https://s.example.com/healthz"}}]))
    lp = legacy[0]["providers"]
    check(
        "old-style declarations stay valid: uptime inferred keel-stack (blackbox), notify inferred feishu, errors undeclared",
        lp["uptime"] == {"provider": "keel-stack", "source": "inferred"}
        and lp["notify"]["provider"] == "feishu" and lp["errors"]["provider"] is None,
        json.dumps(lp),
    )
    gl, _ = resolve({**stack([{"name": "g", "tier": "standard"}], ["full-oss"])})
    check("errors inferred keel-stack when the stack runs GlitchTip", gl[0]["providers"]["errors"]["provider"] == "keel-stack")
    bad = {"version": 1, "service": {"name": "x", "providers": {"errors": "rollbar", "uptime": {"provider": "betterstack", "token": "t"}}}}
    errs = validate_health_document(bad)
    check("schema rejects unsupported providers and inline credentials", len(errs) >= 2, str(errs))
    check(
        "levels are cumulative capability sets",
        capabilities_for_level("L0") == ["uptime", "notify"]
        and capabilities_for_level("L3") == ["uptime", "notify", "errors", "heartbeat", "deploy_markers"],
    )
    check(
        "worker / cron: heartbeat (not uptime) is the L0 signal",
        capabilities_for_level("L0", "worker") == ["heartbeat", "notify"]
        and capabilities_for_level("L3", "cron") == ["heartbeat", "notify", "errors", "deploy_markers"],
    )
    wk, errs = resolve(stack([{"name": "w", "tier": "critical", "kind": "worker", "probes": {"readiness": "https://w.example.com/"}, "heartbeats": [{"name": "tick", "max_age": "15m"}]}]))
    check("a worker that declares probes gets them checked from L0 too", not errs and required_capabilities(wk[0], "L0") == ["uptime", "heartbeat", "notify"], str(errs))
    _, errs = resolve(stack([{"name": "w", "tier": "standard", "kind": "cron"}]))
    check("kind cron without heartbeats is rejected", any("needs at least one heartbeat" in e for e in errs), str(errs))

    routed, _ = resolve({**stack([
        {"name": "c", "tier": "critical"}, {"name": "s", "tier": "standard"}, {"name": "b", "tier": "best-effort"},
        {"name": "o", "tier": "best-effort", "alert_route": "data_pipeline"},
        {"name": "d", "tier": "critical", "providers": {"notify": {"provider": "feishu", "route": "ext_api"}}},
    ]), "providers": {"notify": {"provider": "feishu", "tier_routes": {"best-effort": "heartbeat"}}}})
    got = {r["name"]: r["providers"]["notify"]["route"] for r in routed}
    check(
        "alert routes by tier (critical p0_prod, standard p1_ops), tier_routes override, alert_route / service route win",
        got == {"c": "p0_prod", "s": "p1_ops", "b": "heartbeat", "o": "data_pipeline", "d": "ext_api"}
        and all("tier_routes" not in r["providers"]["notify"] for r in routed),
        str(got),
    )
    tagged, _ = resolve({**stack([{"name": "a", "tier": "standard"}, {"name": "b", "tier": "standard", "providers": {"errors": {"provider": "sentry", "tag_value": "jobs"}}}]),
                         "providers": {"errors": {"provider": "sentry", "project": "mono", "tag_key": "server_name", "tag_value": "ignored"}}})
    check(
        "Sentry tag: tag_value defaults to the service name, a stack-wide tag_value is ignored, service override kept",
        [sentry_tag(t) for t in tagged] == [("server_name", "a"), ("server_name", "jobs")]
        and [t["providers"]["errors"]["project"] for t in tagged] == ["mono", "mono"],
        str([t["providers"]["errors"] for t in tagged]),
    )


KEEL_HEADER = "# Generated by keel from keel.yml. Do not edit by hand; change keel.yml and run `keel sync`.\n"


def keel_doc(name: str = "orders-api", **gen: str) -> dict[str, Any]:
    return {
        "version": 1,
        "generated_by": {"tool": "keel", "version": "0.9.0", "source": "keel.yml", "schema_version": "1.1", **gen},
        "service": {"name": name, "tier": "standard", "level": "L1", "probes": {"readiness": f"https://{name}.example.com/readyz"}},
    }


def test_schema_version_and_keel_origin() -> None:
    print("\n[health 4] Schema $id / version, keel-generated files")
    hs = json.loads((REPO_ROOT / ".keel-stack" / "health.schema.json").read_text(encoding="utf-8"))
    check(
        "health schema has the stable $id and x-schema-version the code expects",
        hs["$id"] == HEALTH_SCHEMA_ID and hs["x-schema-version"] == HEALTH_SCHEMA_VERSION
        and HEALTH_SCHEMA_VERSION.split(".")[0] == str(hs["properties"]["version"]["const"]),
        f"{hs.get('$id')} {hs.get('x-schema-version')}",
    )
    check("generated_by block validates (extra generator keys allowed)", validate_health_document(keel_doc(commit="abc123")) == [])
    check("generated_by without tool is rejected", any("tool" in e for e in validate_health_document({**keel_doc(), "generated_by": {"version": "1"}})))
    v2 = validate_health_document({**keel_doc(), "version": 2})
    check("version 2 gets a clear 'newer than this keel-stack' message", len(v2) == 1 and "newer than this keel-stack supports" in v2[0], str(v2))
    check(
        "generator detected from generated_by, from an English or Chinese header comment, not from body comments",
        detect_generator(keel_doc()) == {"tool": "keel", "version": "0.9.0", "source": "keel.yml", "schema_version": "1.1"}
        and detect_generator({}, KEEL_HEADER + "version: 1\n") == {"tool": "keel"}
        and detect_generator({}, "# 由 keel 生成，请勿手改\nversion: 1\n") == {"tool": "keel"}
        and detect_generator({}, "version: 1\n# generated by keel\n") is None
        and detect_generator({}, "# hand written\nversion: 1\n") is None,
    )
    with tempfile.TemporaryDirectory() as td:
        tdir = pathlib.Path(td)
        (tdir / "orders.health.yml").write_text(KEEL_HEADER + yaml.safe_dump(keel_doc(), sort_keys=False), encoding="utf-8")
        (tdir / "comment-only.health.yml").write_text(KEEL_HEADER + yaml.safe_dump({k: v for k, v in keel_doc("jobs-api").items() if k != "generated_by"}, sort_keys=False), encoding="utf-8")
        (tdir / "hand.health.yml").write_text(yaml.safe_dump({k: v for k, v in keel_doc("hand-api").items() if k != "generated_by"}, sort_keys=False), encoding="utf-8")
        newer = keel_doc("future-api", schema_version="1.7")
        newer["service"]["future_field"] = True
        (tdir / "future.health.yml").write_text(yaml.safe_dump(newer, sort_keys=False), encoding="utf-8")
        raw = {"version": 1, "providers": {"notify": "feishu"}, "services": [
            {"name": "orders-api", "health_file": "orders.health.yml"},
            {"name": "jobs-api", "health_file": "comment-only.health.yml"},
            {"name": "hand-api", "health_file": "hand.health.yml"},
            {"name": "inline-api", "tier": "standard", "probes": {"readiness": "https://inline.example.com/"}},
        ]}
        svcs, errs = load_service_health(resolve_config(raw), tdir)
        by = {s["name"]: s["origin"] for s in svcs}
        check(
            "origin: keel generated (block / comment), hand-written file, inline",
            not errs and by["orders-api"] == {"kind": "generated", "file": "orders.health.yml", "tool": "keel", "tool_version": "0.9.0", "from": "keel.yml", "schema_version": "1.1"}
            and by["jobs-api"] == {"kind": "generated", "file": "comment-only.health.yml", "tool": "keel"}
            and by["hand-api"] == {"kind": "file", "file": "hand.health.yml"} and by["inline-api"] == {"kind": "inline"},
            f"{errs} {by}",
        )
        sem_errs, sem_warns = validate_semantics(resolve_config(raw), tdir)
        check("keel-generated health.yml produces no errors or warnings", not sem_errs and not sem_warns, f"{sem_errs} {sem_warns}")
        _, errs = load_service_health(resolve_config({"version": 1, "services": [{"name": "future-api", "health_file": "future.health.yml"}]}), tdir)
        check("a file generated for a newer schema minor explains the mismatch", any("targets health schema 1.7" in e and "upgrade keel-stack" in e for e in errs), str(errs))

        (tdir / "stack.yml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SENTRY_", "BETTERSTACK_", "ALERT_WEBHOOK", "FEISHU_"))}
        cli = str(REPO_ROOT / "bin" / "keel-stack")
        doc = subprocess.run([cli, "doctor", "--offline"], cwd=td, env=env, capture_output=True, text=True)
        docj = subprocess.run([cli, "doctor", "--offline", "--json"], cwd=td, env=env, capture_output=True, text=True)
        origins = {s["name"]: s["origin"]["kind"] for s in json.loads(docj.stdout or "{}").get("services", [])}
        check(
            "doctor shows 来源：keel 生成 (text) and origin (JSON)",
            "来源：keel 生成（来自 keel.yml，keel 0.9.0，文件 orders.health.yml）" in doc.stdout
            and "来源：手写 health.yml（hand.health.yml）" in doc.stdout and "来源：stack.yml 内联声明" in doc.stdout
            and origins == {"orders-api": "generated", "jobs-api": "generated", "hand-api": "file", "inline-api": "inline"},
            doc.stdout + doc.stderr,
        )
        plan = subprocess.run([cli, "plan"], cwd=td, env=env, capture_output=True, text=True)
        check("plan's checkup summary shows the source", "orders-api [standard · api]" in plan.stdout and "来源：keel 生成" in plan.stdout, plan.stdout + plan.stderr)


def test_health_sources() -> None:
    print("\n[health 5] stack.yml health_sources: many service repos at once")
    with tempfile.TemporaryDirectory() as td:
        root = pathlib.Path(td)
        ops = root / "ops"
        ops.mkdir()

        def put(rel: str, doc: dict[str, Any], header: str = KEEL_HEADER) -> None:
            f = root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(header + yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

        put("repos/orders/ops/health.yml", keel_doc("orders-api"))
        put("repos/jobs/ops/health.yml", {**keel_doc("jobs-api"), "version": 2})
        future = keel_doc("pay-api", schema_version="1.4")
        future["service"]["future_field"] = 1
        put("repos/pay/ops/health.yml", future)
        put("repos/broken/ops/health.yml", {**keel_doc("broken-api"), "service": {"name": "broken-api", "tier": "gold"}})
        put("extra/web.health.yml", {k: v for k, v in keel_doc("web").items() if k != "generated_by"}, header="")
        put("extra/dup.health.yml", keel_doc("orders-api"))
        put("extra/node_modules/pkg/health.yml", keel_doc("ignored-api"))
        put("extra/.cache/health.yml", keel_doc("ignored-too"))
        raw = {
            "version": 1,
            "name": "multi",
            "providers": {"notify": "feishu"},
            "health_sources": ["../repos/*/ops/health.yml", "../repos/missing/ops/health.yml", "../extra", "../nowhere/**/health.yml"],
            "services": [{"name": "orders-api", "owner": "team-orders"}],
        }
        check("stack schema accepts health_sources", validate_against_schema(raw) == [], str(validate_against_schema(raw)))
        eff = resolve_config(raw)
        found, issues = discover_health_sources(eff, ops)
        kinds = sorted((i["kind"], i["file"] or i["source"]) for i in issues)
        check(
            "glob and directory entries found; node_modules / hidden dirs skipped",
            sorted(f["name"] for f in found) == ["orders-api", "web"],
            str(found),
        )
        check(
            "issues: two entries that match nothing, version 2, newer minor, invalid, duplicate name",
            kinds == [
                ("duplicate", "../extra/dup.health.yml"),
                ("invalid", "../repos/broken/ops/health.yml"),
                ("not_found", "../nowhere/**/health.yml"),
                ("not_found", "../repos/missing/ops/health.yml"),
                ("version_mismatch", "../repos/jobs/ops/health.yml"),
                ("version_mismatch", "../repos/pay/ops/health.yml"),
            ],
            str(kinds),
        )
        svcs, errs = load_service_health(eff, ops)
        by = {s["name"]: s for s in svcs}
        check(
            "found files become services; a services[] entry without health_file fills gaps; problem files do not block the rest",
            not errs and sorted(by) == ["orders-api", "web"] and by["orders-api"]["owner"] == "team-orders"
            and by["orders-api"]["origin"]["kind"] == "generated" and by["orders-api"]["origin"]["file"] == "../repos/orders/ops/health.yml"
            and by["web"]["origin"] == {"kind": "file", "file": "../extra/web.health.yml"},
            f"{errs} {list(by)}",
        )
        check("discovered files count for the sync fingerprint", (root / "repos/orders/ops/health.yml").resolve() in health_files(eff, ops))
        sem_errs, sem_warns = validate_semantics(eff, ops)
        check("source problems are warnings for check/sync, not errors", not sem_errs and sum("health_sources:" in w for w in sem_warns) == 6, f"{sem_errs} {sem_warns}")

        (ops / "stack.yml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SENTRY_", "BETTERSTACK_", "ALERT_WEBHOOK", "FEISHU_"))}
        cli = str(REPO_ROOT / "bin" / "keel-stack")
        plan = subprocess.run([cli, "plan"], cwd=str(ops), env=env, capture_output=True, text=True)
        check(
            "plan lists the sources: found, not found, version mismatch",
            plan.returncode == 0
            and "✓ 已找到   ../repos/*/ops/health.yml：1 个文件，1 个是生成的（orders-api）" in plan.stdout
            and "❌ 找不到  ../repos/missing/ops/health.yml：" in plan.stdout
            and "⛔ 版本不匹配  ../repos/jobs/ops/health.yml（来自 ../repos/*/ops/health.yml）：version 2 is newer" in plan.stdout
            and "按 health schema 1.4 生成" in plan.stdout
            and "health.yml 来源问题 6" in plan.stdout,
            plan.stdout + plan.stderr,
        )
        gate = subprocess.run([cli, "plan", "--fail-on", "drift", "--json"], cwd=str(ops), env=env, capture_output=True, text=True)
        pj = json.loads(gate.stdout or "{}")
        check("plan --fail-on drift exits 1 on source problems; JSON carries sources", gate.returncode == 1 and pj.get("drift") is True and len(pj["sources"]["issues"]) == 6, gate.stdout[-500:] + gate.stderr)
        doc = subprocess.run([cli, "doctor", "--offline"], cwd=str(ops), env=env, capture_output=True, text=True)
        check("doctor shows the same source section", "health.yml 来源（stack.yml health_sources）" in doc.stdout and "⛔ 版本不匹配" in doc.stdout, doc.stdout + doc.stderr)
        chk = subprocess.run([cli, "sync", "--config", str(ops / "stack.yml")], cwd=str(ops), env=env, capture_output=True, text=True)
        check("keel-stack sync succeeds and warns about the source problems", chk.returncode == 0 and "health_sources:" in chk.stderr, chk.stdout[-300:] + chk.stderr[-600:])

        clean = {**raw, "health_sources": ["../repos/orders/ops/health.yml", "../extra/web.health.yml"]}
        (ops / "stack.yml").write_text(yaml.safe_dump(clean, sort_keys=False), encoding="utf-8")
        _, issues = discover_health_sources(resolve_config(clean), ops)
        check("no issues when every source resolves", issues == [], str(issues))
        pinned = {**raw, "health_sources": ["../extra"], "services": [{"name": "web", "health_file": "../repos/orders/ops/health.yml"}]}
        _, issues = discover_health_sources(resolve_config(pinned), ops)
        check("a services[] health_file pointing elsewhere wins over a found file of the same name", any(i["kind"] == "duplicate" and "web" in i["message"] for i in issues), str(issues))


def main() -> int:
    test_contract_model()
    test_catalog_render()
    test_providers()
    test_schema_version_and_keel_origin()
    test_health_sources()
    print(f"\nHealth summary: {PASSED}/{PASSED + FAILED} checks passed, {FAILED} failed.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
