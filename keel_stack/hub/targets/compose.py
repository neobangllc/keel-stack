"""Self-hosted target: Prometheus + Alertmanager + exporters + alert-relay in Docker Compose."""
from __future__ import annotations

import pathlib
import subprocess
from typing import Any

from ..render import HEADER, SECRETS_DIR, Rendered, ScrapeJob
from .base import GUARDRAILS, Target, compose_secrets, dump, exporter_services, relay_service, wget_health

EXPORTER_ADDR = {"probe": "blackbox:9115", "json_exporter": "json-exporter:7979"}


def prometheus_scrape(job: ScrapeJob) -> dict[str, Any]:
    sc: dict[str, Any] = {"job_name": job.name, "scrape_interval": job.interval, "metrics_path": job.metrics_path}
    if job.scheme != "http":
        sc["scheme"] = job.scheme
    if job.params:
        sc["params"] = job.params
    if job.basic_auth:
        sc["basic_auth"] = {"username": job.basic_auth["username"], "password_file": f"{SECRETS_DIR}/{job.basic_auth['password_secret']}"}
    if job.bearer_secret:
        sc["authorization"] = {"type": "Bearer", "credentials_file": f"{SECRETS_DIR}/{job.bearer_secret}"}
    sc["static_configs"] = [{"targets": [t["address"]], **({"labels": t["labels"]} if t["labels"] else {})} for t in job.targets]
    if job.via:
        sc["relabel_configs"] = [
            {"source_labels": ["__address__"], "target_label": "__param_target"},
            {"source_labels": ["__param_target"], "target_label": "instance"},
            {"target_label": "__address__", "replacement": EXPORTER_ADDR[job.via]},
        ]
    return sc


def prometheus_config(hub: Any, common: Rendered, remote_write: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "global": {"scrape_interval": "15s" if hub.demo else "60s", "evaluation_interval": "15s" if hub.demo else "30s", "external_labels": {"team": hub.name}},
        "rule_files": ["rules/*.yml"],
        "alerting": {"alertmanagers": [{"static_configs": [{"targets": ["alertmanager:9093"]}]}]},
        "scrape_configs": [prometheus_scrape(j) for j in common.jobs],
    }
    return cfg


class ComposeTarget(Target):
    name = "compose"

    def render(self, hub: Any, common: Rendered) -> dict[str, str]:
        files = {"prometheus/prometheus.yml": dump(prometheus_config(hub, common), HEADER)}
        prom_secrets = sorted({j.basic_auth.get("password_secret") for j in common.jobs if j.basic_auth} | {j.bearer_secret for j in common.jobs if j.bearer_secret})
        services: dict[str, Any] = {
            "prometheus": {
                **GUARDRAILS,
                "image": "prom/prometheus:v2.55.1",
                "command": ["--config.file=/etc/prometheus/prometheus.yml", "--storage.tsdb.retention.time=15d", "--storage.tsdb.retention.size=2GB",
                            "--web.enable-lifecycle"],
                "volumes": ["./prometheus:/etc/prometheus:ro", "prometheus-data:/prometheus"],
                **({"secrets": prom_secrets} if prom_secrets else {}),
                "ports": ["127.0.0.1:9090:9090"],
                "mem_limit": "512m",
                "healthcheck": wget_health("http://127.0.0.1:9090/-/ready"),
            },
            "alertmanager": {
                **GUARDRAILS,
                "image": "prom/alertmanager:v0.27.0",
                "command": ["--config.file=/etc/alertmanager/alertmanager.yml", "--storage.path=/alertmanager", "--data.retention=120h"],
                "volumes": ["./alertmanager:/etc/alertmanager:ro", "alertmanager-data:/alertmanager"],
                "secrets": ["relay_token"],
                "ports": ["127.0.0.1:9093:9093"],
                "mem_limit": "128m",
                "healthcheck": wget_health("http://127.0.0.1:9093/-/ready"),
            },
            **exporter_services(common),
            "alert-relay": relay_service(hub),
        }
        all_secrets = prom_secrets + ["relay_token"] + [s for svc in services.values() for s in svc.get("secrets", [])]
        compose = {"name": f"keel-hub-{hub.name}", "services": services, "secrets": compose_secrets(all_secrets, common, hub),
                   "volumes": {"prometheus-data": {}, "alertmanager-data": {}, "relay-state": {}}}
        files["docker-compose.yml"] = dump(compose, HEADER + "\n# Start: docker compose --env-file ../../.env -f docker-compose.yml up -d --build  (or: keel-stack deploy --yes)")
        return files

    def deploy(self, hub: Any, out_dir: pathlib.Path, yes: bool) -> int:
        env_file = hub.base_dir / ".env"
        cmd = ["docker", "compose", "-f", str(out_dir / "docker-compose.yml")]
        if env_file.is_file():
            cmd[2:2] = ["--env-file", str(env_file)]
        cmd += ["up", "-d", "--build"]
        print("$ " + " ".join(cmd))
        if not yes:
            print("dry-run: add --yes to start the stack")
            return 0
        return subprocess.call(cmd)
