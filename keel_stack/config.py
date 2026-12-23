from __future__ import annotations

import copy
import hashlib
import json
import os
import pathlib
import re
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / ".keel-stack" / "schema.json"

DEFAULT_ROUTES: dict[str, str] = {
    "p0_prod": "ALERT_WEBHOOK_P0_PROD",
    "p1_ops": "ALERT_WEBHOOK_P1_OPS",
    "release_git": "ALERT_WEBHOOK_RELEASE_GIT",
    "data_pipeline": "ALERT_WEBHOOK_DATA_PIPELINE",
    "db_errors": "ALERT_WEBHOOK_DB_ERRORS",
    "ext_api": "ALERT_WEBHOOK_EXT_API",
    "heartbeat": "ALERT_WEBHOOK_HEARTBEAT",
}

DEFAULT_CARDINALITY_DROP_ATTRS: list[str] = [
    "tenant_id",
    "user_id",
    "request_id",
    "trace_id",
    "session_id",
    "email",
    "raw_url",
]

DEFAULT_PII_REDACT_KEYS: list[str] = [
    "authorization",
    "cookie",
    "set-cookie",
    "password",
    "passwd",
    "secret",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "refresh_token",
    "credit_card",
]

LOCAL_METRICS_PROVIDERS = {"victoriametrics", "prometheus"}
LOCAL_TRACES_PROVIDERS = {"tempo", "jaeger"}
LOCAL_LOGS_PROVIDERS = {"loki", "clickhouse"}
LOCAL_ERRORS_PROVIDERS = {"glitchtip"}
LOCAL_PROBES_PROVIDERS = {"blackbox", "uptime-kuma"}

VALID_PRESETS = (
    "minimal",
    "full-oss",
    "cloud-hybrid",
    "saas-pg-redis",
    "secure-ingress",
)

DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "name": "keel-stack",
    "presets": ["minimal"],
    "network": {
        "bind_address": "127.0.0.1",
        "docker_network": "keel-stack-net",
        "external_network": False,
        "public_grafana_url": "http://127.0.0.1:3000",
        "public_promql_url": "http://127.0.0.1:8428",
        "public_otlp_url": "http://127.0.0.1:4318",
    },
    "ingress": {
        "provider": "none",
        "domain": "obs.example.com",
        "tls_email": "",
        "auth_otlp": True,
        "auth_promql": True,
        "expose_alert_relay_healthz": True,
        "mem_limit": "128m",
    },
    "otel": {
        "image": "otel/opentelemetry-collector-contrib:0.114.0",
        "mem_limit": "512m",
        "memory_limiter_mib": 384,
        "grpc_port": 4317,
        "http_port": 4318,
        "expose_public": False,
        "cardinality_guard": {
            "enabled": True,
            "drop_attributes": list(DEFAULT_CARDINALITY_DROP_ATTRS),
        },
        "pii_scrub": {
            "enabled": True,
            "redact_keys": list(DEFAULT_PII_REDACT_KEYS),
        },
        "tail_sampling": {
            "enabled": True,
            "decision_wait": "10s",
            "slow_threshold_ms": 1000,
            "normal_sample_percentage": 10,
        },
    },
    "grafana": {
        "enabled": True,
        "image": "grafana/grafana-oss:11.3.1",
        "port": 3000,
        "mem_limit": "384m",
        "org_name": "keel-stack",
    },
    "metrics": {
        "provider": "victoriametrics",
        "retention": "30d",
        "port": 8428,
        "mem_limit": "512m",
        "vmalert_mem_limit": "192m",
        "scrape_interval": "15s",
        "external_endpoint": "",
        "external_headers_env": "EXTERNAL_METRICS_AUTH_HEADER",
        "aws_region": "us-east-1",
        "datadog_site": "datadoghq.com",
    },
    "traces": {
        "provider": "none",
        "retention": "7d",
        "port": 3200,
        "mem_limit": "512m",
        "external_endpoint": "",
        "external_headers_env": "EXTERNAL_TRACES_AUTH_HEADER",
        "datadog_site": "datadoghq.com",
    },
    "logs": {
        "provider": "loki",
        "retention": "14d",
        "port": 3100,
        "mem_limit": "512m",
        "external_endpoint": "",
        "external_headers_env": "EXTERNAL_LOGS_AUTH_HEADER",
        "aliyun_project": "",
        "aliyun_logstore": "",
        "datadog_site": "datadoghq.com",
    },
    "errors": {
        "provider": "none",
        "port": 8000,
        "retention_days": 30,
        "mem_limit": "512m",
        "worker_mem_limit": "384m",
        "postgres_mem_limit": "256m",
        "redis_mem_limit": "128m",
        "external_dsn_env": "SENTRY_DSN",
        "external_url": "",
    },
    "probes": {
        "provider": "blackbox",
        "port": 9115,
        "mem_limit": "128m",
        "tls_expiry_warn_days": 14,
        "targets": [],
    },
    "notify": {
        "provider": "feishu",
        "relay_port": 9095,
        "relay_mem_limit": "128m",
        "retries": 3,
        "retry_delay_seconds": 2,
        "default_runbook_url": "",
        "routes": dict(DEFAULT_ROUTES),
        "deadman": {
            "enabled": True,
            "heartbeat_url": "",
            "interval_seconds": 300,
        },
    },
    "collectors": {
        "cadvisor": True,
        "postgres": False,
        "redis": False,
        "cron_heartbeat": False,
        "cron_max_age_seconds": 3600,
    },
    "services": [],
    "health_sources": [],
    "extensions": {
        "extra_scrape_configs": [],
        "extra_alert_rules_dirs": [],
        "extra_dashboards_dirs": [],
        "extra_otel_exporters": {},
        "extra_otel_pipelines": {},
        "extra_compose_files": [],
    },
}

PRESETS: dict[str, dict[str, Any]] = {
    "minimal": {
        "grafana": {"enabled": True},
        "metrics": {"provider": "victoriametrics", "retention": "30d"},
        "traces": {"provider": "none"},
        "logs": {"provider": "loki", "retention": "14d"},
        "errors": {"provider": "none"},
        "probes": {"provider": "blackbox"},
        "notify": {"provider": "feishu"},
        "collectors": {"cadvisor": True},
    },
    "full-oss": {
        "grafana": {"enabled": True},
        "metrics": {"provider": "victoriametrics", "retention": "30d"},
        "traces": {"provider": "tempo", "retention": "7d"},
        "logs": {"provider": "loki", "retention": "14d"},
        "errors": {"provider": "glitchtip"},
        "probes": {"provider": "blackbox"},
        "notify": {"provider": "feishu"},
        "collectors": {"cadvisor": True},
    },
    "cloud-hybrid": {
        "grafana": {"enabled": True},
        "metrics": {
            "provider": "otlp-external",
            "external_endpoint": "https://otlp.example.com/v1/metrics",
        },
        "traces": {
            "provider": "otlp-external",
            "external_endpoint": "https://otlp.example.com/v1/traces",
        },
        "logs": {
            "provider": "otlp-external",
            "external_endpoint": "https://otlp.example.com/v1/logs",
        },
        "errors": {"provider": "sentry-saas"},
        "probes": {"provider": "blackbox"},
        "notify": {"provider": "feishu"},
        "collectors": {"cadvisor": True},
    },
    "saas-pg-redis": {
        "collectors": {
            "postgres": True,
            "redis": True,
            "cron_heartbeat": True,
        },
    },
    "secure-ingress": {
        "ingress": {
            "provider": "caddy",
            "auth_otlp": True,
            "auth_promql": True,
            "expose_alert_relay_healthz": True,
        },
    },
}


# Top-level keys that configure the optional self-hosted stack. A stack.yml that
# declares hosted providers and none of these runs in hosted-only mode.
SELF_HOSTED_KEYS = ("metrics", "traces", "logs", "errors", "probes", "grafana", "otel", "collectors", "ingress")


def is_hosted_only(raw_cfg: dict[str, Any]) -> bool:
    """Hosted-only mode: `presets: []`, or no presets / self-hosted slots but a `providers:` block.

    Then only alert-relay is rendered (it turns Sentry alerts into Feishu cards);
    everything else is a hosted service checked by doctor / plan.
    """
    presets = raw_cfg.get("presets")
    if presets is not None:
        return len(presets) == 0
    return bool(raw_cfg.get("providers")) and not any(k in raw_cfg for k in SELF_HOSTED_KEYS)


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def parse_duration_hours(dur: str) -> int:
    m = re.fullmatch(r"(\d+)(h|d|w|y)", str(dur).strip())
    if not m:
        raise ValueError(f"Invalid retention duration: {dur!r} (expected e.g. 7d, 14d, 30d, 24h)")
    val = int(m.group(1))
    unit = m.group(2)
    mult = {"h": 1, "d": 24, "w": 24 * 7, "y": 24 * 365}[unit]
    return val * mult


def parse_duration_days(dur: str) -> int:
    hours = parse_duration_hours(dur)
    return max(1, hours // 24)


def parse_mem_mib(mem: str) -> int:
    m = re.fullmatch(r"(\d+)([kmgKMG])", str(mem).strip())
    if not m:
        raise ValueError(f"Invalid memory limit: {mem!r}")
    val = int(m.group(1))
    unit = m.group(2).lower()
    if unit == "k":
        return max(1, val // 1024)
    if unit == "m":
        return val
    return val * 1024


def load_dotenv(path: pathlib.Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        if k:
            env[k] = v
    return env


def resolve_env(base_dir: pathlib.Path) -> dict[str, str]:
    merged = load_dotenv(base_dir / ".env")
    for k, v in os.environ.items():
        if v != "":
            merged[k] = v
    return merged


def _load_schema(schema_path: pathlib.Path | None = None) -> dict[str, Any]:
    path = schema_path or SCHEMA_PATH
    if not path.is_file():
        local_candidate = pathlib.Path.cwd() / ".keel-stack" / "schema.json"
        if local_candidate.is_file():
            path = local_candidate
    return json.loads(path.read_text(encoding="utf-8"))


def validate_against_schema(raw_cfg: Any, schema_path: pathlib.Path | None = None) -> list[str]:
    errs: list[str] = []
    if not isinstance(raw_cfg, dict):
        return ["stack.yml root must be a YAML mapping/object"]

    schema = _load_schema(schema_path)
    try:
        import jsonschema  # type: ignore

        validator = jsonschema.Draft7Validator(schema)
        for err in sorted(validator.iter_errors(raw_cfg), key=lambda e: list(e.path)):
            loc = ".".join(str(p) for p in err.path) or "<root>"
            errs.append(f"schema: {loc}: {err.message}")
        return errs
    except ImportError:
        pass

    # Pure-Python minimal fallback when jsonschema is unavailable
    if raw_cfg.get("version") != 1:
        errs.append("schema: version: must be 1")
    allowed_top = set(schema.get("properties", {}).keys())
    for k in raw_cfg.keys():
        if k not in allowed_top:
            errs.append(f"schema: <root>: unknown top-level key {k!r}")
    presets = raw_cfg.get("presets", [])
    if not isinstance(presets, list):
        errs.append("schema: presets: must be a list")
    else:
        for p in presets:
            if p not in VALID_PRESETS:
                errs.append(f"schema: presets: invalid preset {p!r}")
    return errs


def load_raw_yaml(config_path: pathlib.Path) -> dict[str, Any]:
    if not config_path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {config_path}")
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{config_path}: root must be a YAML mapping")
    return data


def resolve_config(raw_cfg: dict[str, Any]) -> dict[str, Any]:
    eff = copy.deepcopy(DEFAULT_CONFIG)
    hosted = is_hosted_only(raw_cfg)
    presets = raw_cfg.get("presets")
    if presets is None:
        presets = [] if hosted else ["minimal"]
    eff["presets"] = list(presets)

    for preset_name in presets:
        if preset_name in PRESETS:
            eff = deep_merge(eff, PRESETS[preset_name])
    preset_eff = copy.deepcopy(eff)

    # Apply explicit user overrides (excluding None top-level placeholders)
    user_override = {k: v for k, v in raw_cfg.items() if v is not None}
    eff = deep_merge(eff, user_override)

    # A preset's external_endpoint belongs to the provider that preset chose
    # (e.g. cloud-hybrid's otlp-external placeholder). If the user switches the
    # slot to another provider without giving an endpoint, fall back to that
    # provider's own default instead of leaking the placeholder into it.
    for slot in ("metrics", "traces", "logs"):
        user_slot = raw_cfg.get(slot) if isinstance(raw_cfg.get(slot), dict) else {}
        if "external_endpoint" not in user_slot and eff[slot].get("provider") != preset_eff[slot].get("provider"):
            eff[slot]["external_endpoint"] = DEFAULT_CONFIG[slot]["external_endpoint"]

    eff["mode"] = "hosted" if hosted else "self-hosted"
    if hosted:
        # Nothing self-hosted runs except alert-relay.
        eff["grafana"]["enabled"] = False
        for slot in ("metrics", "traces", "logs", "errors", "probes"):
            eff[slot]["provider"] = "none"
        for col in ("cadvisor", "postgres", "redis", "cron_heartbeat"):
            eff["collectors"][col] = False

    # Ensure default routes are always present while respecting overrides
    merged_routes = dict(DEFAULT_ROUTES)
    if isinstance(eff.get("notify", {}).get("routes"), dict):
        merged_routes.update({str(k): str(v) for k, v in eff["notify"]["routes"].items()})
    eff["notify"]["routes"] = merged_routes

    # Normalize metrics default port if prometheus chosen and user didn't explicitly set port
    user_metrics = raw_cfg.get("metrics") if isinstance(raw_cfg.get("metrics"), dict) else {}
    if eff["metrics"]["provider"] == "prometheus" and "port" not in user_metrics:
        eff["metrics"]["port"] = 9090

    # Normalize network public URLs if user didn't override them explicitly
    user_net = raw_cfg.get("network") if isinstance(raw_cfg.get("network"), dict) else {}
    if eff["ingress"]["provider"] == "caddy":
        domain = str(eff["ingress"].get("domain") or "obs.example.com").strip()
        scheme = "http" if domain in ("localhost", "127.0.0.1") or domain.startswith("localhost:") else "https"
        if "public_grafana_url" not in user_net:
            eff["network"]["public_grafana_url"] = f"{scheme}://{domain}"
        if "public_promql_url" not in user_net:
            eff["network"]["public_promql_url"] = f"{scheme}://{domain}/promql"
        if "public_otlp_url" not in user_net:
            eff["network"]["public_otlp_url"] = f"{scheme}://{domain}/otlp"
    else:
        bind = str(eff["network"]["bind_address"])
        host_disp = "127.0.0.1" if bind == "0.0.0.0" else bind
        if "public_grafana_url" not in user_net:
            eff["network"]["public_grafana_url"] = f"http://{host_disp}:{eff['grafana']['port']}"
        if "public_promql_url" not in user_net:
            eff["network"]["public_promql_url"] = f"http://{host_disp}:{eff['metrics']['port']}"
        if "public_otlp_url" not in user_net:
            eff["network"]["public_otlp_url"] = f"http://{host_disp}:{eff['otel']['http_port']}"

    return eff


def validate_keel_alert_rules_file(path: pathlib.Path) -> tuple[list[dict[str, Any]], list[str]]:
    errors: list[str] = []
    if not path.is_file():
        return [], [f"Contract A alert rules file not found: {path}"]
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [], [f"Invalid YAML in alert rules file {path}: {exc}"]
    if not isinstance(doc, dict) or not isinstance(doc.get("groups"), list):
        return [], [f"Alert rules file {path} must contain top-level 'groups' list"]

    groups: list[dict[str, Any]] = []
    for idx, grp in enumerate(doc["groups"]):
        if not isinstance(grp, dict) or not grp.get("name") or not isinstance(grp.get("rules"), list):
            errors.append(f"{path}: groups[{idx}] must define 'name' and 'rules' list")
            continue
        for ridx, rule in enumerate(grp["rules"]):
            if not isinstance(rule, dict):
                errors.append(f"{path}: groups[{idx}].rules[{ridx}] must be a mapping")
                continue
            if not rule.get("alert") and not rule.get("record"):
                errors.append(f"{path}: groups[{idx}].rules[{ridx}] must define 'alert' or 'record'")
            if not rule.get("expr"):
                errors.append(f"{path}: groups[{idx}].rules[{ridx}] missing 'expr'")
        groups.append(grp)
    return groups, errors


def collect_imported_rule_files(eff: dict[str, Any], base_dir: pathlib.Path) -> list[tuple[str, pathlib.Path]]:
    found: list[tuple[str, pathlib.Path]] = []
    for svc in eff.get("services") or []:
        rel = svc.get("keel_alert_rules")
        if rel:
            p = (base_dir / str(rel)).resolve() if not pathlib.Path(str(rel)).is_absolute() else pathlib.Path(str(rel))
            found.append((f"service:{svc['name']}", p))
    for dir_str in (eff.get("extensions") or {}).get("extra_alert_rules_dirs") or []:
        d = (base_dir / str(dir_str)).resolve() if not pathlib.Path(str(dir_str)).is_absolute() else pathlib.Path(str(dir_str))
        if d.is_dir():
            for f in sorted(d.glob("*.y*ml")):
                found.append((f"ext:{dir_str}", f))
        else:
            found.append((f"ext:{dir_str}", d))
    return found


def validate_semantics(
    eff: dict[str, Any],
    base_dir: pathlib.Path,
    strict: bool = False,
) -> tuple[list[str], list[str]]:
    """Return (errors, warnings) for production stability & security guardrails."""
    errors: list[str] = []
    warnings: list[str] = []

    # 1. Retention guardrails for local storage
    if eff["metrics"]["provider"] in LOCAL_METRICS_PROVIDERS:
        ret = eff["metrics"].get("retention")
        if not ret:
            errors.append("guardrail: metrics.retention is required for local metrics providers")
        else:
            try:
                hours = parse_duration_hours(str(ret))
                if hours > 24 * 365:
                    warnings.append(f"guardrail: metrics.retention={ret} exceeds 365d; verify disk capacity")
            except ValueError as exc:
                errors.append(f"guardrail: {exc}")

    if eff["logs"]["provider"] in LOCAL_LOGS_PROVIDERS:
        ret = eff["logs"].get("retention")
        if not ret:
            errors.append("guardrail: logs.retention is required for local logs providers")
        else:
            try:
                parse_duration_hours(str(ret))
            except ValueError as exc:
                errors.append(f"guardrail: {exc}")

    if eff["traces"]["provider"] in LOCAL_TRACES_PROVIDERS:
        ret = eff["traces"].get("retention")
        if not ret:
            errors.append("guardrail: traces.retention is required for local traces providers")
        else:
            try:
                parse_duration_hours(str(ret))
            except ValueError as exc:
                errors.append(f"guardrail: {exc}")

    # 2. Memory limiter vs container mem_limit guardrail
    try:
        otel_mem_mib = parse_mem_mib(eff["otel"]["mem_limit"])
        limiter_mib = int(eff["otel"]["memory_limiter_mib"])
        if limiter_mib >= otel_mem_mib:
            errors.append(
                f"guardrail: otel.memory_limiter_mib ({limiter_mib}MiB) must be strictly less than "
                f"otel.mem_limit ({eff['otel']['mem_limit']} / {otel_mem_mib}MiB) to prevent OOM kills"
            )
    except ValueError as exc:
        errors.append(f"guardrail: {exc}")

    # 3. Security guardrail: unauthenticated 0.0.0.0 exposure
    bind_addr = str(eff["network"]["bind_address"]).strip()
    ingress_prov = eff["ingress"]["provider"]
    if eff["otel"].get("expose_public") and ingress_prov == "none":
        msg = (
            "security: otel.expose_public=true binds OTLP ports directly to 0.0.0.0 without "
            "Bearer auth; enable `ingress.provider: caddy` (or `secure-ingress` preset) instead"
        )
        errors.append(msg)
    if bind_addr == "0.0.0.0" and ingress_prov == "none":
        msg = (
            "security: network.bind_address=0.0.0.0 exposes internal OTLP/PromQL/Grafana ports publicly "
            "without reverse-proxy authentication; bind to 127.0.0.1 and use `ingress.provider: caddy`"
        )
        if strict:
            errors.append(msg)
        else:
            errors.append(msg)

    if ingress_prov == "caddy":
        if not eff["ingress"].get("auth_otlp"):
            msg = "security: ingress.auth_otlp is false — OTLP ingestion endpoint is publicly unauthenticated"
            (errors if strict else warnings).append(msg)
        if not eff["ingress"].get("auth_promql"):
            msg = "security: ingress.auth_promql is false — PromQL endpoint is publicly unauthenticated"
            (errors if strict else warnings).append(msg)

    # 4. OTel safety checks
    if not eff["otel"]["cardinality_guard"]["enabled"]:
        msg = "guardrail: otel.cardinality_guard.enabled is false — high-cardinality labels may explode TSDB memory"
        (errors if strict else warnings).append(msg)
    if not eff["otel"]["pii_scrub"]["enabled"]:
        msg = "security: otel.pii_scrub.enabled is false — sensitive headers/secrets may leak into traces/logs"
        (errors if strict else warnings).append(msg)

    # 5. External provider endpoints sanity check
    for slot in ("metrics", "traces", "logs"):
        prov = eff[slot]["provider"]
        if prov == "otlp-external" and not eff[slot].get("external_endpoint"):
            errors.append(f"config: {slot}.provider=otlp-external requires {slot}.external_endpoint")
    # Host/server monitoring is out of scope (service health only). The key is still
    # accepted so old stack.yml files validate, but it no longer renders anything.
    if (eff.get("collectors") or {}).get("node_exporter"):
        warnings.append(
            "deprecated: collectors.node_exporter is ignored; keel-stack monitors service health, not hosts. "
            "Remove it from stack.yml, or run node_exporter yourself via extensions.extra_compose_files + "
            "extensions.extra_scrape_configs (and your own extensions.extra_alert_rules_dirs)."
        )

    # aws-amp has no usable default: the remote_write URL embeds the workspace ID.
    # Warn (never error, even with --strict) so existing configs keep rendering,
    # but the placeholder no longer ships silently.
    if eff["metrics"]["provider"] == "aws-amp" and not eff["metrics"].get("external_endpoint"):
        region = str(eff["metrics"].get("aws_region") or "us-east-1")
        warnings.append(
            "config: metrics.provider=aws-amp without metrics.external_endpoint renders a placeholder "
            f"remote_write URL (workspace ws-REPLACE-ME); metrics will not reach AMP until you set "
            f"metrics.external_endpoint: https://aps-workspaces.{region}.amazonaws.com/workspaces/<workspace-id>/api/v1/remote_write"
        )

    # 6. Service health contracts (health.yml files and inline declarations)
    from .health.model import load_service_health

    _, health_errs = load_service_health(eff, base_dir)
    errors.extend(health_errs)
    # health_sources problems never block the stack: the file is skipped and plan lists it.
    from .health.model import discover_health_sources

    for issue in discover_health_sources(eff, base_dir)[1]:
        where = issue["file"] or issue["source"]
        warnings.append(f"health_sources: {where}: {issue['kind']}: {issue['message']}")

    # 7. Validate Contract A imported alert rules and extension paths
    for src_label, rule_path in collect_imported_rule_files(eff, base_dir):
        if not rule_path.exists():
            errors.append(f"config: {src_label} references missing alert rules path: {rule_path}")
        elif rule_path.is_file():
            _, r_errs = validate_keel_alert_rules_file(rule_path)
            errors.extend(r_errs)

    for d_str in (eff.get("extensions") or {}).get("extra_dashboards_dirs") or []:
        d = (base_dir / str(d_str)).resolve() if not pathlib.Path(str(d_str)).is_absolute() else pathlib.Path(str(d_str))
        if not d.is_dir():
            errors.append(f"config: extensions.extra_dashboards_dirs missing directory: {d}")

    for c_str in (eff.get("extensions") or {}).get("extra_compose_files") or []:
        c = (base_dir / str(c_str)).resolve() if not pathlib.Path(str(c_str)).is_absolute() else pathlib.Path(str(c_str))
        if not c.is_file():
            errors.append(f"config: extensions.extra_compose_files missing file: {c}")

    return errors, warnings


def compute_fingerprint(eff: dict[str, Any], base_dir: pathlib.Path) -> str:
    h = hashlib.sha256()
    h.update(json.dumps(eff, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    for _, rule_path in collect_imported_rule_files(eff, base_dir):
        if rule_path.is_file():
            h.update(str(rule_path).encode("utf-8"))
            h.update(rule_path.read_bytes())
    from .health.model import health_files

    for hf in health_files(eff, base_dir):
        if hf.is_file():
            h.update(str(hf).encode("utf-8"))
            h.update(hf.read_bytes())
    for d_str in (eff.get("extensions") or {}).get("extra_dashboards_dirs") or []:
        d = (base_dir / str(d_str)).resolve() if not pathlib.Path(str(d_str)).is_absolute() else pathlib.Path(str(d_str))
        if d.is_dir():
            for f in sorted(d.glob("*.json")):
                h.update(f.name.encode("utf-8"))
                h.update(f.read_bytes())
    return h.hexdigest()
