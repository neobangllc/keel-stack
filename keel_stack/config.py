"""stack.yml loading and schema checks.

Since v0.7.0 keel-stack only connects services you already run (hosted providers, your own
Prometheus / Alertmanager / exporters / alert-relay). The self-hosted stack that `sync` / `up`
used to render (presets, OTel Collector, VictoriaMetrics, Loki, Grafana, ...) is gone; its
top-level keys are rejected with a pointer to the migration notes, as are the keys removed in
v0.10.0 (health_sources and the pre-hub notification settings).
"""
from __future__ import annotations

import json
import pathlib
from typing import Any

import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA_PATH = REPO_ROOT / ".keel-stack" / "schema.json"

# Top-level keys of the self-hosted stack removed in v0.7.0.
# (`probes` was one of them until v0.11.0 reused the name for configurable probes.)
REMOVED_KEYS = ("presets", "network", "ingress", "otel", "grafana", "metrics", "traces", "logs", "errors", "collectors", "extensions")
REMOVED_HINT = (
    "removed in keel-stack v0.7.0: keel-stack no longer renders or starts a self-hosted stack. "
    "Run your components yourself and connect them with the notification hub (hub: / resources: / projects:); "
    "see CHANGELOG.md (0.7.0) and docs/notification-hub-run.md"
)

# Top-level keys removed in v0.10.0: the health contract (keel v3 no longer generates health.yml)
# and the pre-hub settings that nothing read any more.
REMOVED_V010_KEYS = ("health_sources", "services", "providers", "credentials")
REMOVED_V010_HINT = {
    "health_sources": "removed in keel-stack v0.10.0 together with the health.yml contract (keel v3 no longer generates health.yml); "
                      "declare each service under projects: (tier, probes, heartbeats, aliases, repos)",
    "services": "removed in keel-stack v0.10.0 (health declarations); declare each service under projects:",
    "providers": "removed in keel-stack v0.10.0 (it fed the health declarations); declare provider instances under resources:",
    "credentials": "removed in keel-stack v0.10.0 (unused since v0.8.0); credentials live under resources.<name>.credentials",
}
LEVELS = ("P0", "P1", "P2")
# hub keys replaced in v0.10.0 by the top-level `notify: {P0: [...], P1: [...], P2: [...]}`
REMOVED_HUB_KEYS = ("routes", "tiers", "mentions")
LEGACY_TIER_ROUTES = {"P0": "p0_prod", "P1": "p1_ops", "P2": "p2_digest"}


def notify_from_legacy(hub: dict[str, Any]) -> dict[str, Any]:
    """The v0.10.0 form of a pre-v0.10.0 hub.routes / hub.tiers / hub.mentions block."""
    routes = hub.get("routes") or {}
    tiers = hub.get("tiers") or {}
    mentions = hub.get("mentions") or {}
    notify: dict[str, list[Any]] = {}
    extra: dict[str, Any] = {}
    for lvl in LEVELS:
        tier = tiers.get(lvl) or {}
        entries = list(routes.get(str(tier.get("route") or LEGACY_TIER_ROUTES[lvl])) or [])
        if tier.get("escalate"):
            entries.append(tier["escalate"])
        out: list[Any] = []
        for e in entries:
            e = dict(e or {})
            channel = str(e.pop("channel", "") or "")
            names = list(e.pop("mention", []) or []) + list(tier.get("mention") or [])
            at = [str((mentions.get(n) or {}).get(channel)) for n in names if (mentions.get(n) or {}).get(channel)]
            url = e.pop("webhook", None) or e.pop("url", None)
            if url and not e and not at:   # a plain webhook: the relay detects the channel from the URL
                out.append(url)
                continue
            item: dict[str, Any] = {}
            if url:
                item["url"] = url
            if channel:
                item["channel"] = channel
            if at:
                item["at"] = at
            item.update(e)
            out.append(item)
        notify[lvl] = out
        if tier.get("repeat"):
            extra.setdefault("repeat", {})[lvl] = tier["repeat"]
        if lvl == "P2" and tier.get("digest"):
            extra["digest"] = {k: v for k, v in tier["digest"].items() if k in ("mode", "at")}
    return {"notify": notify, "hub": extra}


def legacy_notify_errors(raw_cfg: dict[str, Any]) -> list[str]:
    hub = raw_cfg.get("hub") if isinstance(raw_cfg.get("hub"), dict) else {}
    old_hub = [k for k in REMOVED_HUB_KEYS if k in hub]
    notify = raw_cfg.get("notify")
    old_notify = isinstance(notify, dict) and any(k not in LEVELS for k in notify)
    if not old_hub and not old_notify:
        return []
    if old_hub:
        conv = notify_from_legacy(hub)
        snippet = yaml.safe_dump({"notify": conv["notify"]}, sort_keys=False, allow_unicode=True, width=1000).strip()
        if conv["hub"]:
            snippet += "\nhub:   # keep your other hub settings\n" + "\n".join("  " + l for l in yaml.safe_dump(conv["hub"], sort_keys=False, width=1000).strip().splitlines())
        return [f"stack.yml: hub.{', hub.'.join(old_hub)} were replaced in keel-stack v0.10.0 by a top-level `notify:` that maps each level "
                f"straight to its webhooks (the channel is detected from the URL; CHANGELOG.md 0.10.0). Your configuration becomes:\n{snippet}"]
    return ["stack.yml: `notify` with provider / routes / retries is the pre-hub format, removed in keel-stack v0.10.0. "
            "Write notify: { P0: [\"${ALERT_WEBHOOK_P0}\"], P1: [\"${ALERT_WEBHOOK_P1}\"], P2: [\"${ALERT_WEBHOOK_P2}\"] } (CHANGELOG.md 0.10.0)"]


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


def _load_schema(schema_path: pathlib.Path | None = None) -> dict[str, Any]:
    path = schema_path or SCHEMA_PATH
    if not path.is_file():
        local_candidate = pathlib.Path.cwd() / ".keel-stack" / "schema.json"
        if local_candidate.is_file():
            path = local_candidate
    return json.loads(path.read_text(encoding="utf-8"))


def removed_key_errors(raw_cfg: dict[str, Any]) -> list[str]:
    out = [f"stack.yml: `{k}` is {REMOVED_HINT}" for k in REMOVED_KEYS if k in raw_cfg]
    out += [f"stack.yml: `{k}` is {REMOVED_V010_HINT[k]} (CHANGELOG.md 0.10.0)" for k in REMOVED_V010_KEYS if k in raw_cfg]
    return out + legacy_notify_errors(raw_cfg)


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
