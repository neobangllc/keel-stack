from __future__ import annotations

from typing import Any

from ..render import Rendered


class Target:
    """A deploy target decides who scrapes and who evaluates (the user's own Prometheus +
    Alertmanager, or Grafana Cloud). Targets only render configuration: keel-stack never
    deploys, uploads or connects to anything (docs/notification-hub-run.md)."""

    name = ""
    def config_errors(self, hub: Any) -> list[str]:
        return []

    def relay_endpoint(self, hub: Any) -> tuple[str, dict[str, Any]]:
        """URL Alertmanager calls the relay at, plus its http_config."""
        from ..render import RELAY_INGEST_SECRET

        return f"http://{hub.endpoints['relay']}", {"authorization": {"type": "Bearer", "credentials_file": f"{hub.secrets_dir}/{RELAY_INGEST_SECRET}"}}

    def ingest_alertmanager_url(self, hub: Any) -> str:
        """Where the relay POSTs ingested alerts."""
        return f"http://{hub.endpoints['alertmanager']}"

    def components(self, hub: Any) -> list[tuple[str, str, str]]:
        """(component, image key in hub.images.IMAGES, what to mount) for the scraper / engine you run."""
        return [("Prometheus", "prometheus", "prometheus/ -> /etc/prometheus (prometheus.yml, rules/)"),
                ("Alertmanager", "alertmanager", "alertmanager/alertmanager.yml -> /etc/alertmanager/alertmanager.yml")]

    def manual_steps(self, hub: Any) -> list[str]:
        """Markdown for RUNNING.md: how people apply the files to this target's engine."""
        return ["## Apply a new build (reload)", "", "After mounting / merging the new files:", "", "```bash",
                "curl -XPOST <prometheus-url>/-/reload      # needs --web.enable-lifecycle (or send SIGHUP)",
                "curl -XPOST <alertmanager-url>/-/reload",
                f"curl -XPOST -H \"Authorization: Bearer ${hub.admin_token_env}\" <relay-url>/-/reload   # re-reads relay/config.json, restarts digest / IMAP workers",
                "```", ""]

    def render(self, hub: Any, common: Rendered) -> dict[str, str]:
        raise NotImplementedError


def dump(data: Any, header: str) -> str:
    from ..render import dump_yaml

    return dump_yaml(data, header)
