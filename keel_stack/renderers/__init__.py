from __future__ import annotations

import json
import pathlib
from typing import Any

from ..config import REPO_ROOT, compute_fingerprint
from .compose import render_compose_yaml
from .grafana import (
    collect_dashboards,
    render_grafana_alerting_yaml,
    render_grafana_dashboards_provider_yaml,
    render_grafana_datasources_yaml,
)
from .ingress import render_caddyfile
from .metrics_rules import (
    render_alert_rules_yaml,
    render_alertmanager_yaml,
    render_blackbox_yaml,
    render_prometheus_yaml,
    render_vm_scrape_yaml,
)
from .otel import render_otel_collector_yaml
from .storage import (
    render_alert_relay_config_json,
    render_loki_yaml,
    render_tempo_yaml,
)

ALERT_RELAY_SRC_DIR = REPO_ROOT / "services" / "alert-relay"


def relay_build_context(prefix: str = "alert-relay-src") -> dict[str, str]:
    """alert-relay image sources: app.py + Dockerfile + the shared modules it imports
    (keel_stack/notify.py -> keel_notify.py, keel_stack/ingest.py -> keel_ingest.py)."""
    out: dict[str, str] = {}
    for fname in ("Dockerfile", "app.py"):
        src = ALERT_RELAY_SRC_DIR / fname
        if src.is_file():
            out[f"{prefix}/{fname}"] = src.read_text(encoding="utf-8")
    pkg = pathlib.Path(__file__).resolve().parent.parent
    out[f"{prefix}/keel_notify.py"] = (pkg / "notify.py").read_text(encoding="utf-8")
    out[f"{prefix}/keel_ingest.py"] = (pkg / "ingest.py").read_text(encoding="utf-8")
    return out


def render_all(eff: dict[str, Any], base_dir: pathlib.Path) -> tuple[dict[str, str], dict[str, Any]]:
    """Deterministically render all generated/ files in memory.

    Returns (files_map, metadata) where files_map keys are relative paths under generated/.
    """
    files: dict[str, str] = {}

    # 1. OTel Collector config (self-hosted stack only; hosted-only mode renders just alert-relay)
    if eff.get("mode") != "hosted":
        files["otel/otel-collector.yaml"] = render_otel_collector_yaml(eff)

    # 2. Metrics, scrape, alert rules, alertmanager
    m_prov = eff["metrics"]["provider"]
    rules_yaml, imported_rules = render_alert_rules_yaml(eff, base_dir)
    if m_prov == "victoriametrics":
        files["metrics/scrape.yml"] = render_vm_scrape_yaml(eff)
        files["alerts/rules.yml"] = rules_yaml
        files["alertmanager/alertmanager.yml"] = render_alertmanager_yaml(eff)
    elif m_prov == "prometheus":
        files["prometheus/prometheus.yml"] = render_prometheus_yaml(eff)
        files["alerts/rules.yml"] = rules_yaml
        files["alertmanager/alertmanager.yml"] = render_alertmanager_yaml(eff)

    # 2b. Service health contracts: resolved catalog (backend-neutral output)
    from ..health.model import load_service_health, render_catalog_json

    health_services, health_errs = load_service_health(eff, base_dir)
    if health_errs:
        raise ValueError("; ".join(health_errs))
    if health_services:
        files["health/catalog.json"] = render_catalog_json(health_services)

    # 3. Probes
    if eff["probes"]["provider"] == "blackbox":
        files["blackbox/blackbox.yml"] = render_blackbox_yaml()

    # 4. Logs & Traces storage
    if eff["logs"]["provider"] == "loki":
        files["loki/loki.yaml"] = render_loki_yaml(eff)
    if eff["traces"]["provider"] == "tempo":
        files["tempo/tempo.yaml"] = render_tempo_yaml(eff)

    # 5. Alert Relay config & build context
    # Always render a self-contained build context: app.py + Dockerfile plus the
    # shared notifier (keel_stack/notify.py -> keel_notify.py), so the image and
    # `keel-stack notify-test` run the exact same delivery code.
    alert_relay_context = "./alert-relay-src"
    if eff["notify"]["provider"] != "alertmanager":
        files["alert-relay/config.json"] = render_alert_relay_config_json(eff, health_services)
        files.update(relay_build_context())

    # 6. Grafana GitOps provisioning
    if eff["grafana"].get("enabled", True):
        files["grafana/provisioning/datasources/datasources.yml"] = render_grafana_datasources_yaml(eff)
        files["grafana/provisioning/dashboards/dashboards.yml"] = render_grafana_dashboards_provider_yaml()
        files["grafana/provisioning/alerting/contact-points.yml"] = render_grafana_alerting_yaml(eff)
        for dash_name, dash_content in collect_dashboards(eff, base_dir).items():
            files[f"grafana/dashboards/{dash_name}"] = dash_content

    # 7. Caddy secure ingress
    if eff["ingress"]["provider"] == "caddy":
        files["caddy/Caddyfile"] = render_caddyfile(eff)

    # 8. Docker Compose
    files["docker-compose.yml"] = render_compose_yaml(eff, base_dir, alert_relay_context=alert_relay_context)

    # 9. State fingerprint for drift detection
    fp = compute_fingerprint(eff, base_dir)
    state = {
        "schema_version": 1,
        "stack_name": eff["name"],
        "presets": eff["presets"],
        "fingerprint": fp,
        "imported_rules": imported_rules,
        "files": sorted(files.keys()),
    }
    files[".keel-stack-state.json"] = json.dumps(state, indent=2, sort_keys=True) + "\n"

    return files, state


def sync_to_disk(files: dict[str, str], out_dir: pathlib.Path, check_only: bool = False) -> dict[str, list[str]]:
    """Write rendered files deterministically or check for drift against out_dir."""
    created: list[str] = []
    updated: list[str] = []
    removed: list[str] = []
    unchanged: list[str] = []

    expected_rel = set(files.keys())
    existing_rel: set[str] = set()
    if out_dir.is_dir():
        for p in out_dir.rglob("*"):
            if p.is_file():
                existing_rel.add(p.relative_to(out_dir).as_posix())

    for rel in sorted(expected_rel):
        target = out_dir / rel
        content = files[rel]
        if target.is_file():
            if target.read_text(encoding="utf-8") == content:
                unchanged.append(rel)
                continue
            updated.append(rel)
        else:
            created.append(rel)
        if not check_only:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    for rel in sorted(existing_rel - expected_rel):
        removed.append(rel)
        if not check_only:
            p = out_dir / rel
            p.unlink(missing_ok=True)

    # Prune empty directories when writing
    if not check_only and out_dir.is_dir():
        for d in sorted((p for p in out_dir.rglob("*") if p.is_dir()), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass

    return {
        "created": created,
        "updated": updated,
        "removed": removed,
        "unchanged": unchanged,
    }
