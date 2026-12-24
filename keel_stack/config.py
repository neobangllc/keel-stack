"""stack.yml loading and resolution.

Since v0.7.0 keel-stack only connects services you already run (hosted providers, your own
Prometheus / Alertmanager / exporters / alert-relay). The self-hosted stack that `sync` / `up`
used to render (presets, OTel Collector, VictoriaMetrics, Loki, Grafana, ...) is gone; its
top-level keys are rejected with a pointer to the migration notes.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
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

# Top-level keys of the self-hosted stack removed in v0.7.0.
REMOVED_KEYS = ("presets", "network", "ingress", "otel", "grafana", "metrics", "traces", "logs", "errors", "probes", "collectors", "extensions")
REMOVED_HINT = (
    "removed in keel-stack v0.7.0: keel-stack no longer renders or starts a self-hosted stack. "
    "Run your components yourself and connect them with the notification hub (hub: / resources: / projects:); "
    "see CHANGELOG.md (0.7.0) and docs/notification-hub-run.md"
)

DEFAULT_CONFIG: dict[str, Any] = {
    "version": 1,
    "name": "keel-stack",
    # Legacy direct notifications (v0.4 health engine, `notify-test`, alert-relay /webhook/sentry).
    "notify": {
        "provider": "feishu",
        "retries": 3,
        "retry_delay_seconds": 2,
        "default_runbook_url": "",
        "routes": dict(DEFAULT_ROUTES),
    },
    "providers": {},
    "credentials": {},
    "services": [],
    "health_sources": [],
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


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


def removed_key_errors(raw_cfg: dict[str, Any]) -> list[str]:
    return [f"stack.yml: `{k}` is {REMOVED_HINT}" for k in REMOVED_KEYS if k in raw_cfg]


def validate_against_schema(raw_cfg: Any, schema_path: pathlib.Path | None = None) -> list[str]:
    if not isinstance(raw_cfg, dict):
        return ["stack.yml root must be a YAML mapping/object"]
    removed = removed_key_errors(raw_cfg)
    if removed:
        return removed
    schema = _load_schema(schema_path)
    try:
        import jsonschema  # type: ignore

        validator = jsonschema.Draft7Validator(schema)
        return [
            f"schema: {'.'.join(str(p) for p in err.path) or '<root>'}: {err.message}"
            for err in sorted(validator.iter_errors(raw_cfg), key=lambda e: list(e.path))
        ]
    except ImportError:
        pass
    errs: list[str] = []
    if raw_cfg.get("version") != 1:
        errs.append("schema: version: must be 1")
    for k in raw_cfg:
        if k not in schema.get("properties", {}):
            errs.append(f"schema: <root>: unknown top-level key {k!r}")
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
    """Defaults + stack.yml. Hub blocks (hub / resources / projects) pass through untouched."""
    eff = deep_merge(DEFAULT_CONFIG, {k: v for k, v in raw_cfg.items() if k not in REMOVED_KEYS})
    routes = dict(DEFAULT_ROUTES)
    routes.update({str(k): str(v) for k, v in (eff["notify"].get("routes") or {}).items()})
    eff["notify"]["routes"] = routes
    return eff


def validate_semantics(eff: dict[str, Any], base_dir: pathlib.Path, strict: bool = False) -> tuple[list[str], list[str]]:
    """(errors, warnings) for the health declarations and health_sources."""
    errors: list[str] = []
    warnings: list[str] = []
    from .health.model import discover_health_sources, load_service_health

    _, health_errs = load_service_health(eff, base_dir)
    errors.extend(health_errs)
    for issue in discover_health_sources(eff, base_dir)[1]:
        where = issue["file"] or issue["source"]
        warnings.append(f"health_sources: {where}: {issue['kind']}: {issue['message']}")
    for svc in eff.get("services") or []:
        if isinstance(svc, dict) and svc.get("keel_alert_rules"):
            warnings.append(f"services.{svc.get('name')}.keel_alert_rules is ignored since v0.7.0 (it fed the removed self-hosted rule engine)")
    return errors, warnings
