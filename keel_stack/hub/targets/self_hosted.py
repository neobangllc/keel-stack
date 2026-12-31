"""Self-hosted target: your own Prometheus + Alertmanager."""
from __future__ import annotations

from typing import Any

from ..render import HEADER, Rendered, ScrapeJob
from .base import Target, dump



def prometheus_scrape(hub: Any, job: ScrapeJob) -> dict[str, Any]:
    sc: dict[str, Any] = {"job_name": job.name, "scrape_interval": job.interval, "metrics_path": job.metrics_path}
    if job.timeout:
        sc["scrape_timeout"] = job.timeout
    if job.scheme != "http":
        sc["scheme"] = job.scheme
    if job.params:
        sc["params"] = job.params
    if job.basic_auth:
        sc["basic_auth"] = {"username": job.basic_auth["username"], "password_file": f"{hub.secrets_dir}/{job.basic_auth['password_secret']}"}
    if job.bearer_secret:
        sc["authorization"] = {"type": "Bearer", "credentials_file": f"{hub.secrets_dir}/{job.bearer_secret}"}
    sc["static_configs"] = [{"targets": [t["address"]], **({"labels": t["labels"]} if t["labels"] else {})} for t in job.targets]
    if job.via:
        sc["relabel_configs"] = [
            {"source_labels": ["__address__"], "target_label": "__param_target"},
            {"source_labels": ["__param_target"], "target_label": "instance"},
            {"target_label": "__address__", "replacement": hub.endpoints[job.via]},
        ]
    return sc


def prometheus_config(hub: Any, common: Rendered) -> dict[str, Any]:
    return {
        "global": {"scrape_interval": "15s" if hub.demo else "60s", "evaluation_interval": "15s" if hub.demo else "30s", "external_labels": {"team": hub.name}},
        "rule_files": ["rules/*.yml"],
        "alerting": {"alertmanagers": [{"static_configs": [{"targets": [hub.endpoints["alertmanager"]]}]}]},
        "scrape_configs": [prometheus_scrape(hub, j) for j in common.jobs],
    }


class SelfHostedTarget(Target):
    name = "self-hosted"

    def render(self, hub: Any, common: Rendered) -> dict[str, str]:
        return {"prometheus/prometheus.yml": dump(prometheus_config(hub, common), HEADER)}
