from __future__ import annotations

import pathlib
from typing import Any

from ..render import Rendered


class Target:
    """A deploy target decides who scrapes and who evaluates. It never starts containers:
    since v0.6.0 keel-stack only generates configuration (docs/notification-hub-run.md)."""

    name = ""
    #: True when `keel-stack deploy` syncs configuration to a hosted engine (it never starts containers)
    uploads = False

    def config_errors(self, hub: Any) -> list[str]:
        return []

    def relay_endpoint(self, hub: Any) -> tuple[str, dict[str, Any]]:
        """URL Alertmanager calls the relay at, plus its http_config."""
        return f"http://{hub.endpoints['relay']}", {"authorization": {"type": "Bearer", "credentials_file": f"{hub.secrets_dir}/relay_token"}}

    def ingest_alertmanager_url(self, hub: Any) -> str:
        """Where the relay POSTs ingested alerts."""
        return f"http://{hub.endpoints['alertmanager']}"

    def api(self, hub: Any, env: Any) -> dict[str, Any]:
        """Where the running engine's APIs are (used by doctor / verify / silence)."""
        return {"alertmanager": "http://127.0.0.1:9093", "alertmanager_headers": {}, "alertmanager_ready": "/-/ready", "prometheus": "http://127.0.0.1:9090"}

    def components(self, hub: Any) -> list[tuple[str, str, str]]:
        """(component, image key in hub.images.IMAGES, what to mount) for the scraper / engine you run."""
        return [("Prometheus", "prometheus", "prometheus/ -> /etc/prometheus (prometheus.yml, rules/)"),
                ("Alertmanager", "alertmanager", "alertmanager/alertmanager.yml -> /etc/alertmanager/alertmanager.yml")]

    def render(self, hub: Any, common: Rendered) -> dict[str, str]:
        raise NotImplementedError

    def deploy(self, hub: Any, out_dir: pathlib.Path, yes: bool) -> int:
        raise NotImplementedError


def dump(data: Any, header: str) -> str:
    from ..render import dump_yaml

    return dump_yaml(data, header)
