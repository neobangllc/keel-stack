from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from typing import Any

import yaml

from . import __version__
from .config import DEFAULT_ROUTES, REMOVED_HINT, load_raw_yaml, resolve_config, resolve_env, validate_against_schema, validate_semantics
from .notify import send_reliable


def _load_validated(config_path: pathlib.Path, strict: bool = False) -> tuple[dict[str, Any], list[str], list[str]]:
    raw = load_raw_yaml(config_path)
    schema_errs = validate_against_schema(raw)
    if schema_errs:
        return {}, schema_errs, []
    eff = resolve_config(raw)
    sem_errs, sem_warns = validate_semantics(eff, config_path.parent, strict=strict)
    return eff, sem_errs, sem_warns


REMOVED_COMMANDS = {
    "init": "keel-stack init (it wrote a self-hosted stack.yml with presets)",
    "sync": "keel-stack sync (it rendered the self-hosted stack and docker-compose into generated/)",
    "up": "keel-stack up (it started the self-hosted stack with docker compose)",
    "down": "keel-stack down (it stopped the self-hosted stack)",
    "status": "keel-stack status (it showed the self-hosted stack's presets and containers)",
}


def cmd_removed(args: argparse.Namespace) -> int:
    print(
        f"error: {REMOVED_COMMANDS[args.command]} was {REMOVED_HINT}.\n"
        "Connect what you already run instead:\n"
        "  keel-stack build      # notification hub: native configs for your Prometheus / Alertmanager / exporters / alert-relay\n"
        "  keel-stack doctor     # are the components reachable, configs current, rules loaded?\n"
        "  keel-stack plan       # hosted providers (Sentry, Better Stack): what to wire",
        file=sys.stderr,
    )
    return 2


def cmd_check(args: argparse.Namespace) -> int:
    """Validate stack.yml: schema, health declarations, and the hub block (no files are written)."""
    cfg_path = pathlib.Path(args.config).resolve()
    try:
        eff, errs, warns = _load_validated(cfg_path, strict=bool(args.strict))
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    hub_errs: list[str] = []
    if not errs and load_raw_yaml(cfg_path).get("hub"):
        from .hub.model import load_hub

        hub = load_hub(load_raw_yaml(cfg_path), cfg_path.parent)
        hub_errs, warns = hub.errors, warns + hub.warnings
    for w in warns:
        print(f"warning: {w}", file=sys.stderr)
    for e in errs + hub_errs:
        print(f"error: {e}", file=sys.stderr)
    if errs or hub_errs or (args.strict and warns):
        return 1
    print(f"OK: {cfg_path.name} is valid")
    return 0


def cmd_notify_test(args: argparse.Namespace) -> int:
    cfg_path = pathlib.Path(args.config).resolve()
    base_dir = cfg_path.parent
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
    runbook = str(notify_cfg.get("default_runbook_url") or "")
    links = {"runbook": runbook} if runbook else {}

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


def _provider_names() -> list[str]:
    from .providers import REGISTRY

    return list(REGISTRY)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="keel-stack",
        description="Connect the services you already run: alert notification hub (build / doctor / verify) and hosted providers (plan / apply).",
    )
    p.add_argument("--version", action="version", version=f"keel-stack {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    # removed in v0.7.0: print a migration hint and exit 2
    for name in REMOVED_COMMANDS:
        p_rm = sub.add_parser(name, help=f"Removed in v0.7.0 ({name}); prints migration hints", add_help=True)
        p_rm.add_argument("rest", nargs=argparse.REMAINDER)
        p_rm.set_defaults(func=cmd_removed)

    # check
    p_check = sub.add_parser("check", help="Validate stack.yml (schema, health declarations, hub block); writes nothing")
    p_check.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p_check.add_argument("--strict", action="store_true", help="Treat warnings as errors")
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

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
