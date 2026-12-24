from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

import yaml

from . import __version__
from .config import (
    DEFAULT_ROUTES,
    LOCAL_LOGS_PROVIDERS,
    LOCAL_METRICS_PROVIDERS,
    LOCAL_TRACES_PROVIDERS,
    REPO_ROOT,
    SCHEMA_PATH,
    VALID_PRESETS,
    collect_imported_rule_files,
    compute_fingerprint,
    load_raw_yaml,
    resolve_config,
    resolve_env,
    validate_against_schema,
    validate_semantics,
)
from .notify import build_observability_links, send_reliable
from .renderers import render_all, sync_to_disk


def _config_and_dirs(config_arg: str) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    cfg_path = pathlib.Path(config_arg).resolve()
    base_dir = cfg_path.parent
    out_dir = base_dir / "generated"
    return cfg_path, base_dir, out_dir


def _load_validated(config_path: pathlib.Path, strict: bool = False) -> tuple[dict[str, Any], list[str], list[str]]:
    raw = load_raw_yaml(config_path)
    schema_errs = validate_against_schema(raw)
    if schema_errs:
        return {}, schema_errs, []
    eff = resolve_config(raw)
    sem_errs, sem_warns = validate_semantics(eff, config_path.parent, strict=strict)
    return eff, sem_errs, sem_warns


def _check_drift(eff: dict[str, Any], base_dir: pathlib.Path, out_dir: pathlib.Path) -> tuple[bool, dict[str, list[str]]]:
    files, _ = render_all(eff, base_dir)
    diff = sync_to_disk(files, out_dir, check_only=True)
    drifted = bool(diff["created"] or diff["updated"] or diff["removed"])
    return drifted, diff


def _compose_cmd_args(eff: dict[str, Any], base_dir: pathlib.Path, out_dir: pathlib.Path) -> list[str]:
    args = ["docker", "compose", "-f", str(out_dir / "docker-compose.yml")]
    env_file = base_dir / ".env"
    if env_file.is_file():
        args.extend(["--env-file", str(env_file)])
    for extra in (eff.get("extensions") or {}).get("extra_compose_files") or []:
        p = (base_dir / str(extra)).resolve() if not pathlib.Path(str(extra)).is_absolute() else pathlib.Path(str(extra))
        args.extend(["-f", str(p)])
    return args


def _init_stack_yml(presets: list[str], name: str) -> str:
    presets_yaml = "\n".join(f"  - {p}" for p in presets)
    lines = [
        "# yaml-language-server: $schema=.keel-stack/schema.json",
        "version: 1",
        f"name: {name}",
        "",
        "presets:",
        presets_yaml,
        "",
        "network:",
        "  bind_address: 127.0.0.1",
    ]
    if "secure-ingress" in presets:
        lines.extend(
            [
                "",
                "ingress:",
                "  provider: caddy",
                "  domain: obs.example.com",
            ]
        )
    if "cloud-hybrid" in presets:
        lines.extend(
            [
                "",
                "metrics:",
                "  provider: otlp-external",
                "  external_endpoint: https://otlp.example.com/v1/metrics",
                "traces:",
                "  provider: otlp-external",
                "  external_endpoint: https://otlp.example.com/v1/traces",
                "logs:",
                "  provider: otlp-external",
                "  external_endpoint: https://otlp.example.com/v1/logs",
            ]
        )
    lines.extend(
        [
            "",
            "# Onboard SaaS services (optional; supports keel Contract A alert rule import):",
            "# services:",
            "#   - name: my-saas-api",
            "#     health_url: https://api.example.com/healthz",
            "#     ready_url: https://api.example.com/readyz",
            "#     alert_route: p0_prod",
            "#     keel_alert_rules: ../my-saas-api/ops/keel-alert-rules.yml",
            "",
        ]
    )
    return "\n".join(lines)


def cmd_init(args: argparse.Namespace) -> int:
    presets = [p.strip() for p in str(args.preset).split(",") if p.strip()]
    for p in presets:
        if p not in VALID_PRESETS:
            print(f"error: unknown preset {p!r} (valid: {', '.join(VALID_PRESETS)})", file=sys.stderr)
            return 1

    target_dir = pathlib.Path(args.dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    stack_file = target_dir / "stack.yml"
    env_example = target_dir / ".env.example"
    local_schema = target_dir / ".keel-stack" / "schema.json"

    if stack_file.exists() and not args.force:
        print(f"error: {stack_file} already exists (use --force to overwrite)", file=sys.stderr)
        return 1

    # Ensure local schema exists for IDE autocomplete
    if SCHEMA_PATH.is_file() and (not local_schema.exists() or args.force):
        local_schema.parent.mkdir(parents=True, exist_ok=True)
        if local_schema.resolve() != SCHEMA_PATH.resolve():
            shutil.copy2(SCHEMA_PATH, local_schema)

    stack_file.write_text(_init_stack_yml(presets, args.name), encoding="utf-8")
    print(f"wrote {stack_file}")

    src_env_example = REPO_ROOT / ".env.example"
    if src_env_example.is_file() and (not env_example.exists() or args.force):
        if env_example.resolve() != src_env_example.resolve():
            shutil.copy2(src_env_example, env_example)
            print(f"wrote {env_example}")

    # Automatically run sync
    sync_ns = argparse.Namespace(config=str(stack_file), check=False)
    return cmd_sync(sync_ns)


def cmd_sync(args: argparse.Namespace) -> int:
    cfg_path, base_dir, out_dir = _config_and_dirs(args.config)
    try:
        eff, errs, warns = _load_validated(cfg_path, strict=False)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for w in warns:
        print(f"warning: {w}", file=sys.stderr)
    if errs:
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
        return 1

    try:
        files, state = render_all(eff, base_dir)
    except Exception as exc:
        print(f"error: failed to render configuration: {exc}", file=sys.stderr)
        return 1

    diff = sync_to_disk(files, out_dir, check_only=bool(args.check))
    drifted = bool(diff["created"] or diff["updated"] or diff["removed"])

    if args.check:
        if drifted:
            print(
                f"drift detected in {out_dir}: "
                f"{len(diff['created'])} to create, {len(diff['updated'])} to update, {len(diff['removed'])} to remove",
                file=sys.stderr,
            )
            for rel in diff["created"]:
                print(f"  + {rel}", file=sys.stderr)
            for rel in diff["updated"]:
                print(f"  ~ {rel}", file=sys.stderr)
            for rel in diff["removed"]:
                print(f"  - {rel}", file=sys.stderr)
            return 1
        print(f"OK: {out_dir} is in sync with {cfg_path.name} ({len(files)} files, fingerprint={state['fingerprint'][:12]})")
        return 0

    print(
        f"synced {out_dir} ({len(diff['created'])} created, {len(diff['updated'])} updated, "
        f"{len(diff['removed'])} removed, {len(diff['unchanged'])} unchanged; fingerprint={state['fingerprint'][:12]})"
    )
    if state["imported_rules"]:
        print(f"  imported Contract A alert rules: {', '.join(state['imported_rules'])}")
    return 0


def cmd_up(args: argparse.Namespace) -> int:
    cfg_path, base_dir, out_dir = _config_and_dirs(args.config)
    try:
        eff, errs, warns = _load_validated(cfg_path)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if errs:
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
        return 1

    drifted, _ = _check_drift(eff, base_dir, out_dir)
    if drifted:
        print(
            "error: generated/ is missing or out of sync with stack.yml; run `keel-stack sync` first.",
            file=sys.stderr,
        )
        return 1

    cmd = _compose_cmd_args(eff, base_dir, out_dir)
    for prof in args.profile or []:
        cmd.extend(["--profile", prof])
    cmd.append("up")
    if not args.no_detach:
        cmd.append("-d")
    cmd.append("--build")
    print(f"+ {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(base_dir))
    return proc.returncode


def cmd_down(args: argparse.Namespace) -> int:
    cfg_path, base_dir, out_dir = _config_and_dirs(args.config)
    compose_file = out_dir / "docker-compose.yml"
    if not compose_file.is_file():
        print(f"error: {compose_file} does not exist (run `keel-stack sync` first)", file=sys.stderr)
        return 1
    eff, _, _ = _load_validated(cfg_path)
    cmd = _compose_cmd_args(eff or {}, base_dir, out_dir)
    cmd.append("down")
    if args.volumes:
        cmd.append("-v")
    print(f"+ {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(base_dir))
    return proc.returncode


def _validate_generated_compose_guardrails(compose_path: pathlib.Path, eff: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        return [f"{compose_path}: missing 'services' mapping"]
    for name, svc in data["services"].items():
        if not isinstance(svc, dict):
            continue
        if not svc.get("mem_limit"):
            errs.append(f"compose guardrail: service {name!r} missing mem_limit")
        if svc.get("restart") != "unless-stopped":
            errs.append(f"compose guardrail: service {name!r} must set restart: unless-stopped")
        if not svc.get("healthcheck"):
            errs.append(f"compose guardrail: service {name!r} missing healthcheck")
        logging_cfg = svc.get("logging") or {}
        if logging_cfg.get("driver") != "json-file":
            errs.append(f"compose guardrail: service {name!r} missing json-file log rotation")

    # Verify local metrics container carries explicit retention flag
    svcs = data["services"]
    if eff["metrics"]["provider"] == "victoriametrics" and "victoriametrics" in svcs:
        cmd_str = " ".join(str(x) for x in (svcs["victoriametrics"].get("command") or []))
        if "--retentionPeriod=" not in cmd_str:
            errs.append("retention guardrail: victoriametrics missing --retentionPeriod")
    if eff["metrics"]["provider"] == "prometheus" and "prometheus" in svcs:
        cmd_str = " ".join(str(x) for x in (svcs["prometheus"].get("command") or []))
        if "--storage.tsdb.retention.time=" not in cmd_str:
            errs.append("retention guardrail: prometheus missing --storage.tsdb.retention.time")
    return errs


def _validate_generated_storage_retention(out_dir: pathlib.Path, eff: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    if eff["logs"]["provider"] == "loki":
        lp = out_dir / "loki" / "loki.yaml"
        if lp.is_file():
            ld = yaml.safe_load(lp.read_text(encoding="utf-8")) or {}
            if not (ld.get("compactor") or {}).get("retention_enabled") or not (ld.get("limits_config") or {}).get("retention_period"):
                errs.append("retention guardrail: loki.yaml missing compactor retention_enabled or limits_config.retention_period")
    if eff["traces"]["provider"] == "tempo":
        tp = out_dir / "tempo" / "tempo.yaml"
        if tp.is_file():
            td = yaml.safe_load(tp.read_text(encoding="utf-8")) or {}
            if not ((td.get("compactor") or {}).get("compaction") or {}).get("block_retention"):
                errs.append("retention guardrail: tempo.yaml missing compactor.compaction.block_retention")
    return errs


def _validate_otel_guardrails(otel_path: pathlib.Path, eff: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    data = yaml.safe_load(otel_path.read_text(encoding="utf-8"))
    pipelines = ((data or {}).get("service") or {}).get("pipelines") or {}
    for pname, pcfg in pipelines.items():
        procs = pcfg.get("processors") or []
        if not procs or procs[0] != "memory_limiter":
            errs.append(f"otel guardrail: pipeline {pname!r} must start with memory_limiter (got {procs})")
    if "metrics" in pipelines and eff["otel"]["cardinality_guard"]["enabled"]:
        if "attributes/cardinality_guard" not in (pipelines["metrics"].get("processors") or []):
            errs.append("otel guardrail: metrics pipeline missing attributes/cardinality_guard")
    return errs


def _run_live_smoke(eff: dict[str, Any]) -> list[str]:
    errs: list[str] = []
    bind = "127.0.0.1" if eff["network"]["bind_address"] == "0.0.0.0" else eff["network"]["bind_address"]

    hosted = eff.get("mode") == "hosted"
    checks: list[tuple[str, str]] = [] if hosted else [("otel-collector health", f"http://{bind}:13133/")]
    if eff["metrics"]["provider"] == "victoriametrics":
        checks.append(("victoriametrics health", f"http://{bind}:{eff['metrics']['port']}/health"))
        checks.append(("victoriametrics promql", f"http://{bind}:{eff['metrics']['port']}/api/v1/query?query=up"))
    elif eff["metrics"]["provider"] == "prometheus":
        checks.append(("prometheus health", f"http://{bind}:{eff['metrics']['port']}/-/healthy"))
        checks.append(("prometheus promql", f"http://{bind}:{eff['metrics']['port']}/api/v1/query?query=up"))
    if eff["logs"]["provider"] == "loki":
        checks.append(("loki ready", f"http://{bind}:{eff['logs']['port']}/ready"))
    if eff["traces"]["provider"] == "tempo":
        checks.append(("tempo ready", f"http://{bind}:{eff['traces']['port']}/ready"))
    if eff["grafana"].get("enabled", True):
        checks.append(("grafana health", f"http://{bind}:{eff['grafana']['port']}/api/health"))
    if eff["notify"]["provider"] != "alertmanager":
        checks.append(("alert-relay deadman healthz", f"http://{bind}:{eff['notify']['relay_port']}/healthz"))

    for label, url in checks:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                if resp.getcode() < 200 or resp.getcode() >= 300:
                    errs.append(f"live: {label} ({url}) returned HTTP {resp.getcode()}")
                else:
                    print(f"  [live ok] {label} -> HTTP {resp.getcode()}")
        except Exception as exc:
            errs.append(f"live: {label} ({url}) failed: {exc}")
    if hosted:
        return errs  # hosted-only: alert-relay is the only container

    # Inject a lightweight OTLP JSON metric smoke point into OTel Collector HTTP endpoint
    otlp_url = f"http://{bind}:{eff['otel']['http_port']}/v1/metrics"
    now_ns = str(int(time.time() * 1e9))
    smoke_payload = {
        "resourceMetrics": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "keel-stack-smoke"}}]
                },
                "scopeMetrics": [
                    {
                        "metrics": [
                            {
                                "name": "keel_stack_smoke_check_total",
                                "sum": {
                                    "aggregationTemporality": 2,
                                    "isMonotonic": True,
                                    "dataPoints": [
                                        {
                                            "timeUnixNano": now_ns,
                                            "asInt": "1",
                                        }
                                    ],
                                },
                            }
                        ]
                    }
                ],
            }
        ]
    }
    try:
        req = urllib.request.Request(
            otlp_url,
            data=json.dumps(smoke_payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.getcode() < 200 or resp.getcode() >= 300:
                errs.append(f"live: OTLP smoke ingest ({otlp_url}) returned HTTP {resp.getcode()}")
            else:
                print(f"  [live ok] OTLP metric smoke ingest -> HTTP {resp.getcode()}")
    except Exception as exc:
        errs.append(f"live: OTLP smoke ingest ({otlp_url}) failed: {exc}")

    return errs


def cmd_check(args: argparse.Namespace) -> int:
    cfg_path, base_dir, out_dir = _config_and_dirs(args.config)
    all_errors: list[str] = []
    all_warnings: list[str] = []

    try:
        eff, errs, warns = _load_validated(cfg_path, strict=bool(args.strict))
        all_errors.extend(errs)
        all_warnings.extend(warns)
    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    if eff and not errs:
        # 1. Drift check
        if not (out_dir / "docker-compose.yml").is_file():
            all_errors.append(f"generated/docker-compose.yml not found; run `keel-stack sync` first")
        else:
            drifted, _ = _check_drift(eff, base_dir, out_dir)
            if drifted:
                all_errors.append("drift: generated/ is out of sync with stack.yml (run `keel-stack sync`)")

            # 2. Validate every generated YAML & JSON file syntax
            for f in sorted(out_dir.rglob("*")):
                if not f.is_file():
                    continue
                if f.suffix in (".yml", ".yaml"):
                    try:
                        yaml.safe_load(f.read_text(encoding="utf-8"))
                    except Exception as exc:
                        all_errors.append(f"yaml syntax error in {f.relative_to(base_dir)}: {exc}")
                elif f.suffix == ".json":
                    try:
                        json.loads(f.read_text(encoding="utf-8"))
                    except Exception as exc:
                        all_errors.append(f"json syntax error in {f.relative_to(base_dir)}: {exc}")

            # 3. Compose, retention & OTel guardrails
            all_errors.extend(_validate_generated_compose_guardrails(out_dir / "docker-compose.yml", eff))
            all_errors.extend(_validate_generated_storage_retention(out_dir, eff))
            otel_path = out_dir / "otel" / "otel-collector.yaml"
            if otel_path.is_file():
                all_errors.extend(_validate_otel_guardrails(otel_path, eff))

            # 4. Real `docker compose config --quiet` check (when docker is available)
            if shutil.which("docker"):
                cmd = _compose_cmd_args(eff, base_dir, out_dir) + ["config", "--quiet"]
                proc = subprocess.run(cmd, cwd=str(base_dir), capture_output=True, text=True)
                if proc.returncode != 0:
                    all_errors.append(f"docker compose config failed: {(proc.stderr or proc.stdout).strip()}")
            else:
                all_warnings.append("docker CLI not found in PATH; skipped `docker compose config` validation")

            # 5. Optional live runtime smoke checks
            if args.live and not all_errors:
                all_errors.extend(_run_live_smoke(eff))

    for w in all_warnings:
        print(f"WARN: {w}", file=sys.stderr)
    if all_errors:
        for e in all_errors:
            print(f"FAIL: {e}", file=sys.stderr)
        return 1

    mode = "static + live" if args.live else "static"
    print(f"OK: keel-stack check passed ({mode}, strict={bool(args.strict)})")
    return 0


def cmd_notify_test(args: argparse.Namespace) -> int:
    cfg_path, base_dir, _ = _config_and_dirs(args.config)
    try:
        eff, errs, _ = _load_validated(cfg_path)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if errs:
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
        return 1

    notify_cfg = eff["notify"]
    provider = notify_cfg["provider"]
    if provider == "alertmanager":
        provider = "webhook"

    routes = notify_cfg.get("routes") or DEFAULT_ROUTES
    route_name = str(args.route)
    env_var = routes.get(route_name)
    if not env_var:
        print(f"error: unknown route {route_name!r} (available: {', '.join(sorted(routes.keys()))})", file=sys.stderr)
        return 1

    env_map = resolve_env(base_dir)
    primary_url = env_map.get(env_var, "").strip() or env_map.get("ALERT_WEBHOOK_URL", "").strip()
    fallback_url = env_map.get("ALERT_WEBHOOK_FALLBACK", "").strip()
    sign_secret = env_map.get("FEISHU_SIGN_SECRET", "").strip()
    routing_key = env_map.get("PAGERDUTY_ROUTING_KEY", "").strip()

    service_sample = (eff.get("services") or [{}])[0].get("name", eff["name"])
    links = build_observability_links(
        grafana_url=eff["network"]["public_grafana_url"],
        service=str(service_sample),
        runbook_url=str(notify_cfg.get("default_runbook_url") or ""),
        has_loki=eff["logs"]["provider"] == "loki",
        has_tempo=eff["traces"]["provider"] == "tempo",
    )

    title = f"[TEST][{route_name}] keel-stack notification check ({eff['name']})"
    message = (
        f"**Stack**: `{eff['name']}`\n"
        f"**Route**: `{route_name}` (`{env_var}`)\n"
        f"**Provider**: `{provider}`\n"
        f"**Signed (Feishu)**: `{'yes' if (provider == 'feishu' and sign_secret) else 'no'}`\n"
        f"**Fallback configured**: `{'yes' if fallback_url else 'no'}`"
    )

    if args.dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "provider": provider,
                    "route": route_name,
                    "env_var": env_var,
                    "primary_configured": bool(primary_url),
                    "fallback_configured": bool(fallback_url),
                    "feishu_signed": bool(provider == "feishu" and sign_secret),
                    "title": title,
                    "links": links,
                },
                indent=2,
            )
        )
        return 0

    result = send_reliable(
        provider=provider,
        primary_url=primary_url,
        fallback_url=fallback_url,
        sign_secret=sign_secret,
        title=title,
        message=message,
        severity="INFO",
        event="notify.test",
        color="green",
        links=links,
        meta={"route": route_name, "stack": eff["name"]},
        retries=int(notify_cfg.get("retries", 3)),
        retry_delay=float(args.retry_delay if args.retry_delay is not None else notify_cfg.get("retry_delay_seconds", 2)),
        routing_key=routing_key,
    )

    if result["delivered"]:
        print(
            f"OK: notification delivered (provider={provider}, route={route_name}, "
            f"attempts={result['attempts']}, fallback={result['used_fallback']}): {result['detail']}"
        )
        return 0

    print(
        f"FAIL: notification delivery failed (provider={provider}, route={route_name}, "
        f"attempts={result['attempts']}): {result['detail']}",
        file=sys.stderr,
    )
    return 1


def _docker_running_status(eff: dict[str, Any], base_dir: pathlib.Path, out_dir: pathlib.Path) -> list[dict[str, str]]:
    if not shutil.which("docker") or not (out_dir / "docker-compose.yml").is_file():
        return []
    cmd = _compose_cmd_args(eff, base_dir, out_dir) + ["ps", "--format", "json"]
    proc = subprocess.run(cmd, cwd=str(base_dir), capture_output=True, text=True)
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    out: list[dict[str, str]] = []
    raw = proc.stdout.strip()
    try:
        parsed = json.loads(raw)
        items = parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        items = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    for item in items:
        if isinstance(item, dict):
            out.append(
                {
                    "service": str(item.get("Service") or item.get("Name") or ""),
                    "state": str(item.get("State") or ""),
                    "health": str(item.get("Health") or ""),
                }
            )
    return out


def cmd_doctor(args: argparse.Namespace) -> int:
    from .doctor import diagnose, exit_code, render_text, to_json
    from .hub.cli_hub import has_hub, hub_doctor

    if has_hub(args.config) and not getattr(args, "health", False):
        return hub_doctor(args)

    cfg_path = pathlib.Path(args.config).resolve()
    if not cfg_path.is_file():
        print(f"error: {cfg_path} not found", file=sys.stderr)
        return 2
    eff, errs, _ = _load_validated(cfg_path)
    if errs:
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
        return 2
    from . import credentials

    credentials.activate(eff, cfg_path.parent)
    report = diagnose(eff, cfg_path.parent, only=args.service, offline=bool(args.offline))
    if args.service and not report["services"]:
        print(f"error: no managed service named {args.service!r}", file=sys.stderr)
        return 2
    print(to_json(report) if args.json else render_text(report))
    return exit_code(report, args.fail_on)


def cmd_verify(args: argparse.Namespace) -> int:
    from .hub.cli_hub import has_hub, hub_verify

    if has_hub(args.config) and not getattr(args, "health", False):
        return hub_verify(args)
    from .verify import render_text as verify_text
    from .verify import run_verify
    from .verify import to_json as verify_json

    cfg_path = pathlib.Path(args.config).resolve()
    if not cfg_path.is_file():
        print(f"error: {cfg_path} not found", file=sys.stderr)
        return 2
    eff, errs, _ = _load_validated(cfg_path)
    if errs:
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
        return 2
    from . import credentials

    credentials.activate(eff, cfg_path.parent)
    report = run_verify(
        eff, cfg_path.parent, only=args.service, capability=args.capability,
        yes=bool(args.yes), timeout=float(args.timeout), hold=float(args.hold),
    )
    if args.service and not report["results"]:
        print(f"error: no managed service named {args.service!r}", file=sys.stderr)
        return 2
    print(verify_json(report) if args.json else verify_text(report))
    return 1 if report["failed"] else 0


def _load_for_providers(config_arg: str) -> tuple[dict[str, Any], pathlib.Path] | None:
    from . import credentials

    cfg_path = pathlib.Path(config_arg).resolve()
    if not cfg_path.is_file():
        print(f"error: {cfg_path} not found", file=sys.stderr)
        return None
    eff, errs, _ = _load_validated(cfg_path)
    if errs:
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
        return None
    credentials.activate(eff, cfg_path.parent)
    return eff, cfg_path.parent


def _build_plan(args: argparse.Namespace, eff: dict[str, Any], base_dir: pathlib.Path, with_levels: bool) -> Any:
    from .plan import build_plan

    try:
        return build_plan(eff, base_dir, only_service=args.service, only_provider=args.provider, prune=bool(args.prune), with_levels=with_levels)
    except LookupError as exc:
        print(f"error: {exc.args[0]}", file=sys.stderr)
        return None


def cmd_plan(args: argparse.Namespace) -> int:
    from .plan import render_text, to_dict, to_json

    loaded = _load_for_providers(args.config)
    if loaded is None:
        return 2
    plan = _build_plan(args, *loaded, with_levels=True)
    if plan is None:
        return 2
    if args.json:
        print(to_json(to_dict(plan)))
    else:
        print(render_text(plan, "keel-stack plan（只读：对比 YAML 和各服务商的实际状态，不做任何改动）"))
        if plan.writes():
            print("运行 keel-stack apply 执行这些改动（CI 里加 --yes）。")
    if args.fail_on == "drift" and plan.drift:
        return 1
    return 1 if plan.summary()["error"] else 0


def cmd_apply(args: argparse.Namespace) -> int:
    from .plan import confirm, render_results, render_text, run_apply, to_dict, to_json

    loaded = _load_for_providers(args.config)
    if loaded is None:
        return 2
    plan = _build_plan(args, *loaded, with_levels=False)
    if plan is None:
        return 2
    writes = plan.writes()
    s = plan.summary()
    incomplete = bool(s["blocked"] or s["unknown"] or s["error"])
    if not args.json:
        print(render_text(plan, "keel-stack apply"))
    if not writes:
        if args.json:
            print(to_json({**to_dict(plan), "applied": []}))
        else:
            print("\n没有要执行的改动。")
        return 1 if incomplete else 0
    if not args.yes and not confirm(len(writes)):
        print("未执行：需要确认（输入 yes），非交互环境（CI）请加 --yes。", file=sys.stderr)
        return 1
    results = run_apply(plan)
    if args.json:
        print(to_json({**to_dict(plan), "applied": results}))
    else:
        print(render_results(results))
        if s["manual"]:
            print(f"还有 {s['manual']} 项要人工处理（见上面 👀 标记）。")
    return 1 if incomplete or any(r["result"] != "done" for r in results) else 0


def cmd_setup(args: argparse.Namespace) -> int:
    """Deprecated: `setup sentry-feishu` is `plan --provider sentry` / `apply --provider sentry --yes`."""
    print(
        "提示：setup sentry-feishu 已并入 keel-stack plan / apply，以后请用："
        "keel-stack plan --provider sentry（看计划）、keel-stack apply --provider sentry（执行）。",
        file=sys.stderr,
    )
    ns = argparse.Namespace(config=args.config, service=args.service, provider="sentry", prune=False, json=args.json, yes=True, fail_on=None)
    if args.apply:
        return cmd_apply(ns)
    from .plan import render_text, to_dict, to_json

    loaded = _load_for_providers(args.config)
    if loaded is None:
        return 2
    plan = _build_plan(ns, *loaded, with_levels=False)
    if plan is None:
        return 2
    print(to_json(to_dict(plan)) if args.json else render_text(plan, "keel-stack setup sentry-feishu（= keel-stack plan --provider sentry，只读）"))
    s = plan.summary()
    return 1 if s["blocked"] or s["unknown"] or s["error"] else 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg_path, base_dir, out_dir = _config_and_dirs(args.config)
    try:
        eff, errs, _ = _load_validated(cfg_path)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if errs:
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
        return 1

    drifted, _ = _check_drift(eff, base_dir, out_dir)
    fp = compute_fingerprint(eff, base_dir)
    imported_files = [str(p) for _, p in collect_imported_rule_files(eff, base_dir) if p.is_file()]
    probe_targets = [t["url"] for t in (eff["probes"].get("targets") or [])]
    for svc in eff.get("services") or []:
        if svc.get("health_url"):
            probe_targets.append(svc["health_url"])
        if svc.get("ready_url"):
            probe_targets.append(svc["ready_url"])
    probe_targets = list(dict.fromkeys(probe_targets))

    env_map = resolve_env(base_dir)
    if eff["errors"]["provider"] == "glitchtip":
        sentry_dsn = f"http://<key>@127.0.0.1:{eff['errors']['port']}/1 (create project in GlitchTip UI)"
    elif eff["errors"]["provider"] in ("sentry-saas", "sentry-external"):
        dsn_env = str(eff["errors"].get("external_dsn_env") or "SENTRY_DSN")
        sentry_dsn = env_map.get(dsn_env) or f"${{{dsn_env}}}"
    else:
        sentry_dsn = "(disabled)"

    status_data: dict[str, Any] = {
        "version": __version__,
        "name": eff["name"],
        "config": str(cfg_path),
        "presets": eff["presets"],
        "drifted": drifted,
        "fingerprint": fp[:12],
        "slots": {
            "metrics": eff["metrics"]["provider"],
            "traces": eff["traces"]["provider"],
            "logs": eff["logs"]["provider"],
            "errors": eff["errors"]["provider"],
            "probes": eff["probes"]["provider"],
            "notify": eff["notify"]["provider"],
            "ingress": eff["ingress"]["provider"],
        },
        "retention": {
            "metrics": eff["metrics"]["retention"] if eff["metrics"]["provider"] in LOCAL_METRICS_PROVIDERS else "external",
            "traces": eff["traces"]["retention"] if eff["traces"]["provider"] in LOCAL_TRACES_PROVIDERS else "external/none",
            "logs": eff["logs"]["retention"] if eff["logs"]["provider"] in LOCAL_LOGS_PROVIDERS else "external/none",
            "errors": f"{eff['errors']['retention_days']}d" if eff["errors"]["provider"] == "glitchtip" else "external/none",
        },
        "collectors": eff["collectors"],
        "services": [s["name"] for s in (eff.get("services") or [])],
        "imported_rule_files": imported_files,
        "probe_targets": probe_targets,
        "endpoints": {
            "OTEL_EXPORTER_OTLP_ENDPOINT": eff["network"]["public_otlp_url"],
            "PROMQL_URL": eff["network"]["public_promql_url"],
            "GRAFANA_URL": eff["network"]["public_grafana_url"] if eff["grafana"].get("enabled", True) else "(disabled)",
            "SENTRY_DSN": sentry_dsn,
        },
        "docker_containers": _docker_running_status(eff, base_dir, out_dir),
    }

    if args.json:
        print(json.dumps(status_data, indent=2))
        return 0

    print(f"keel-stack v{__version__} — {status_data['name']}")
    print(f"  Config:      {status_data['config']}")
    print(f"  Presets:     {', '.join(status_data['presets'])}")
    print(f"  Sync state:  {'DRIFTED (run keel-stack sync)' if drifted else 'in sync'} ({status_data['fingerprint']})")
    print("  Slots:")
    for k, v in status_data["slots"].items():
        print(f"    {k:<10} {v}")
    print("  Retention:")
    for k, v in status_data["retention"].items():
        print(f"    {k:<10} {v}")
    print(f"  Services:    {', '.join(status_data['services']) or '(none)'}")
    print(f"  Rule files:  {len(imported_files)} imported")
    print(f"  Probes:      {len(probe_targets)} target(s)")
    print("  Endpoints:")
    for k, v in status_data["endpoints"].items():
        print(f"    {k}={v}")
    if status_data["docker_containers"]:
        print("  Docker Runtime:")
        for c in status_data["docker_containers"]:
            h = f" ({c['health']})" if c["health"] else ""
            print(f"    - {c['service']}: {c['state']}{h}")
    return 0


def _provider_names() -> list[str]:
    from .providers import REGISTRY

    return list(REGISTRY)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="keel-stack",
        description="Pluggable, cloud-agnostic Docker runtime health and observability framework.",
    )
    p.add_argument("--version", action="version", version=f"keel-stack {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    # init
    p_init = sub.add_parser("init", help="Initialize stack.yml and .env.example, then sync generated/")
    p_init.add_argument(
        "--preset",
        default="minimal",
        help="Preset or comma-separated presets (minimal|full-oss|cloud-hybrid|saas-pg-redis|secure-ingress)",
    )
    p_init.add_argument("--name", default="keel-stack", help="Stack name (default: keel-stack)")
    p_init.add_argument("--dir", default=".", help="Target directory (default: current directory)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing stack.yml / .env.example")
    p_init.set_defaults(func=cmd_init)

    # sync
    p_sync = sub.add_parser("sync", help="Validate stack.yml and deterministically render generated/")
    p_sync.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_sync.add_argument("--check", action="store_true", help="Check for drift without modifying generated/")
    p_sync.set_defaults(func=cmd_sync)

    # up
    p_up = sub.add_parser("up", help="Start the stack via docker compose (verifies zero drift first)")
    p_up.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_up.add_argument("--profile", action="append", help="Optional docker compose profile")
    p_up.add_argument("--no-detach", action="store_true", help="Run in foreground instead of detached mode")
    p_up.set_defaults(func=cmd_up)

    # down
    p_down = sub.add_parser("down", help="Stop the stack via docker compose")
    p_down.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_down.add_argument("--volumes", action="store_true", help="Also remove named data volumes")
    p_down.set_defaults(func=cmd_down)

    # check
    p_check = sub.add_parser("check", help="Run static guardrails, compose config validation, and optional live checks")
    p_check.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_check.add_argument("--live", action="store_true", help="Also run live runtime HTTP health & OTLP smoke checks")
    p_check.add_argument("--strict", action="store_true", help="Treat security/stability warnings as errors")
    p_check.set_defaults(func=cmd_check)

    # notify-test
    p_nt = sub.add_parser("notify-test", help="Verify end-to-end alert notification channel delivery")
    p_nt.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_nt.add_argument(
        "--route",
        default="p0_prod",
        help="Logical route name (p0_prod|p1_ops|release_git|data_pipeline|db_errors|ext_api|heartbeat)",
    )
    p_nt.add_argument("--dry-run", action="store_true", help="Preview notification config and links without sending")
    p_nt.add_argument("--retry-delay", type=float, default=None, help="Override retry delay in seconds (useful in tests)")
    p_nt.set_defaults(func=cmd_notify_test)

    # doctor
    p_dr = sub.add_parser(
        "doctor",
        help="Service health checkup: per service and capability, is it connected? (reads provider APIs, never changes them)",
    )
    p_dr.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_dr.add_argument("--service", help="Only check this service")
    p_dr.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    p_dr.add_argument("--offline", action="store_true", help="Do not call provider APIs; report declarations only")
    p_dr.add_argument(
        "--fail-on",
        choices=["missing", "partial", "unverified"],
        help="Exit 1 if a capability required by the target level is at or below this status (for CI)",
    )
    p_dr.add_argument("--health", action="store_true", help="With a hub: block, run the service health checkup (L0-L3) instead of the hub report")
    from .hub.cli_hub import add_endpoint_args, register as register_hub

    add_endpoint_args(p_dr)
    p_dr.set_defaults(func=cmd_doctor)

    # verify
    p_vf = sub.add_parser("verify", help="End-to-end test that alerts really arrive (dry-run unless --yes)")
    p_vf.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_vf.add_argument("--service", help="Only verify this service")
    p_vf.add_argument("--capability", choices=["all", "notify", "errors", "uptime"], default="all")
    p_vf.add_argument("--yes", action="store_true", help="Actually send test signals (otherwise print the plan)")
    p_vf.add_argument("--timeout", type=float, default=90.0, help="Seconds to wait for each confirmation (default 90)")
    p_vf.add_argument("--hold", type=float, default=60.0, help="Seconds before auto-resolving the uptime test incident (default 60)")
    p_vf.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    p_vf.add_argument("--health", action="store_true", help="With a hub: block, run the service health verify instead of the hub drill")
    p_vf.add_argument("--severity", help="Hub drill: which severities (default P0,P1,P2)")
    p_vf.add_argument("--flush-digest", action="store_true", help="Hub drill: send the P2 digest right away")
    p_vf.add_argument("--keep", action="store_true", help="Hub drill: do not resolve the test alerts afterwards")
    add_endpoint_args(p_vf)
    p_vf.set_defaults(func=cmd_verify)
    register_hub(sub)

    # setup
    p_pl = sub.add_parser("plan", help="Compare the YAML with each provider's real state: what is missing, what apply would create or change (read-only)")
    p_pl.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_pl.add_argument("--service", help="Only this service")
    p_pl.add_argument("--provider", choices=sorted(_provider_names()), help="Only this provider plugin")
    p_pl.add_argument("--prune", action="store_true", help="Also plan deleting keel-stack-managed resources that are no longer declared")
    p_pl.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    p_pl.add_argument("--fail-on", choices=["drift"], default=None, help="drift: exit 1 when changes are pending or a provider could not be read (CI gate)")
    p_pl.set_defaults(func=cmd_plan)

    p_ap = sub.add_parser("apply", help="Carry out the plan (asks for confirmation; --yes in CI). Idempotent")
    p_ap.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_ap.add_argument("--service", help="Only this service")
    p_ap.add_argument("--provider", choices=sorted(_provider_names()), help="Only this provider plugin")
    p_ap.add_argument("--prune", action="store_true", help="Also delete keel-stack-managed resources that are no longer declared")
    p_ap.add_argument("--yes", action="store_true", help="Do not ask for confirmation")
    p_ap.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    p_ap.set_defaults(func=cmd_apply)

    p_su = sub.add_parser("setup", help="Deprecated: use `keel-stack plan` / `keel-stack apply --provider sentry`")
    p_su.add_argument("recipe", choices=["sentry-feishu"], help="sentry-feishu: Sentry project + new-issue alert rule -> alert-relay -> Feishu")
    p_su.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_su.add_argument("--service", help="Only this service")
    p_su.add_argument("--apply", action="store_true", help="Actually change the provider (otherwise print the plan)")
    p_su.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    p_su.set_defaults(func=cmd_setup)

    # status
    p_st = sub.add_parser("status", help="Show active presets, providers, retention, endpoints, and Docker status")
    p_st.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_st.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_st.set_defaults(func=cmd_status)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
