from __future__ import annotations

import pathlib
from typing import Any

import yaml

from ..render import RELAY_PORT, SECRETS_DIR, Rendered, ScrapeJob

GUARDRAILS = {
    "restart": "unless-stopped",
    "logging": {"driver": "json-file", "options": {"max-size": "20m", "max-file": "3"}},
}


def wget_health(url: str) -> dict[str, Any]:
    return {"test": ["CMD", "wget", "-q", "--spider", url], "interval": "30s", "timeout": "5s", "retries": 3}


class Target:
    name = ""
    experimental = False

    def config_errors(self, hub: Any) -> list[str]:
        return []

    def relay_endpoint(self, hub: Any) -> tuple[str, dict[str, Any]]:
        return f"http://alert-relay:{RELAY_PORT}", {"authorization": {"type": "Bearer", "credentials_file": f"{SECRETS_DIR}/relay_token"}}

    def ingest_alertmanager_url(self, hub: Any) -> str:
        return "http://alertmanager:9093"

    def api(self, hub: Any, env: Any) -> dict[str, Any]:
        """Where the running engine's APIs are (used by doctor / verify / silence)."""
        return {"alertmanager": "http://127.0.0.1:9093", "alertmanager_headers": {}, "alertmanager_ready": "/-/ready", "prometheus": "http://127.0.0.1:9090"}

    def render(self, hub: Any, common: Rendered) -> dict[str, str]:
        raise NotImplementedError

    def deploy(self, hub: Any, out_dir: pathlib.Path, yes: bool) -> int:
        raise NotImplementedError


def relay_service(hub: Any, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    env = {"ALERT_RELAY_PORT": str(RELAY_PORT), "ALERT_RELAY_CONFIG": "/etc/alert-relay/config.json"}
    for var in hub.env_vars():
        env[var] = f"${{{var}:?set {var} in .env}}" if var == hub.relay_token_env else f"${{{var}:-}}"
    env["DEADMAN_HEARTBEAT_URL"] = "${DEADMAN_HEARTBEAT_URL:-}"
    env.update(extra_env or {})
    return {
        **GUARDRAILS,
        "build": "./alert-relay-src",
        "image": f"keel-stack-hub-relay:{hub.name}",
        "environment": env,
        "volumes": ["./relay/config.json:/etc/alert-relay/config.json:ro", "relay-state:/var/lib/alert-relay"],
        "ports": [f"{RELAY_PORT}:{RELAY_PORT}"],
        # lets a webhook on the Docker host (local test sink, tunnel) be reached as host.docker.internal
        "extra_hosts": ["host.docker.internal:host-gateway"],
        "mem_limit": "128m",
        "healthcheck": {"test": ["CMD", "python3", "-c", f"import urllib.request;urllib.request.urlopen('http://127.0.0.1:{RELAY_PORT}/healthz',timeout=3)"],
                        "interval": "30s", "timeout": "5s", "retries": 3},
    }


def exporter_services(common: Rendered) -> dict[str, Any]:
    svcs: dict[str, Any] = {}
    if common.needs.get("probe"):
        svcs["blackbox"] = {
            **GUARDRAILS,
            "image": "prom/blackbox-exporter:v0.25.0",
            "command": ["--config.file=/etc/blackbox/blackbox.yml"],
            "volumes": ["./blackbox:/etc/blackbox:ro"],
            "mem_limit": "64m",
            "healthcheck": wget_health("http://127.0.0.1:9115/-/healthy"),
        }
    if common.needs.get("json_exporter"):
        jx_secrets = sorted(sid for sid in common.secrets if any(f"{SECRETS_DIR}/{sid}" in v for k, v in common.files.items() if k == "json_exporter/config.yml"))
        svcs["json-exporter"] = {
            **GUARDRAILS,
            "image": "prometheuscommunity/json-exporter:v0.7.0",
            "command": ["--config.file=/etc/json_exporter/config.yml"],
            "volumes": ["./json_exporter:/etc/json_exporter:ro"],
            **({"secrets": jx_secrets} if jx_secrets else {}),
            "mem_limit": "64m",
            "healthcheck": wget_health("http://127.0.0.1:7979/metrics"),
        }
    return svcs


def compose_secrets(ids: list[str], common: Rendered, hub: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for sid in sorted(set(ids)):
        env = hub.relay_token_env if sid == "relay_token" else common.secrets[sid]
        out[sid] = {"environment": env}
    return out


def dump(data: Any, header: str) -> str:
    from ..render import dump_yaml

    return dump_yaml(data, header)
