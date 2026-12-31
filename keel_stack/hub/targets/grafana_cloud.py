"""Grafana Cloud target: Grafana Cloud hosts Prometheus (Mimir) and Alertmanager.

You run Alloy (scraping, remote_write), the exporters and alert-relay. The rules and the
Alertmanager config are the same files as self-hosted; upload them yourself with mimirtool or
cortextool (docs/notification-hub-run.md §6). The rendered Alertmanager config carries the
placeholder __ALERT_RELAY_INGEST_TOKEN__ where the relay ingest token goes: replace it in a temporary
copy at upload time, never in generated/.
"""
from __future__ import annotations

import json
import re
from typing import Any


from ..render import HEADER, Rendered, ScrapeJob
from .base import Target

TOKEN_PLACEHOLDER = "__ALERT_RELAY_INGEST_TOKEN__"
RULES_NAMESPACE = "keel-stack-hub"


def _ident(s: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", s).strip("_").lower()


def _q(s: str) -> str:
    return json.dumps(str(s))


def alloy_config(hub: Any, common: Rendered) -> str:
    out = [
        "// " + HEADER.lstrip("# "),
        "// Grafana Cloud target: scrape locally, remote_write to Grafana Cloud Prometheus.",
        "",
        'prometheus.remote_write "cloud" {',
        "  endpoint {",
        '    url = sys.env("GRAFANA_CLOUD_PROM_URL") + "/push"',
        "    basic_auth {",
        '      username = sys.env("GRAFANA_CLOUD_PROM_USER")',
        '      password = sys.env("GRAFANA_CLOUD_API_KEY")',
        "    }",
        "  }",
        f"  external_labels = {{ team = {_q(hub.name)} }}",
        "}",
        "",
    ]
    used_secrets = sorted({j.basic_auth.get("password_secret") for j in common.jobs if j.basic_auth} | {j.bearer_secret for j in common.jobs if j.bearer_secret})
    for sid in used_secrets:
        out += [f'local.file "{_ident(sid)}" {{', f'  filename  = "{hub.secrets_dir}/{sid}"', "  is_secret = true", "}", ""]
    n = 0
    for job in common.jobs:
        targets = job.targets
        for t in targets:
            n += 1
            labels = dict(t["labels"])
            params = {k: list(v) for k, v in job.params.items()}
            if job.via:
                labels["instance"] = t["address"]
                labels["__address__"] = hub.endpoints[job.via]
                params["target"] = [t["address"]]
            else:
                labels["__address__"] = t["address"]
            tgt = ", ".join(f"{_q(k)} = {_q(v)}" for k, v in labels.items())
            out.append(f'prometheus.scrape "{_ident(job.name)}_{n}" {{')
            out.append(f"  job_name        = {_q(job.name)}")
            out.append(f"  targets         = [{{ {tgt} }}]")
            out.append(f"  metrics_path    = {_q(job.metrics_path)}")
            out.append(f"  scrape_interval = {_q(job.interval)}")
            if job.timeout:
                out.append(f"  scrape_timeout  = {_q(job.timeout)}")
            if job.scheme != "http":
                out.append(f"  scheme          = {_q(job.scheme)}")
            if params:
                ps = ", ".join(f"{_q(k)} = [{', '.join(_q(x) for x in v)}]" for k, v in params.items())
                out.append(f"  params          = {{ {ps} }}")
            if job.basic_auth:
                out += ["  basic_auth {", f"    username = {_q(job.basic_auth['username'])}",
                        f"    password = local.file.{_ident(job.basic_auth['password_secret'])}.content", "  }"]
            if job.bearer_secret:
                out += ["  authorization {", '    type        = "Bearer"', f"    credentials = local.file.{_ident(job.bearer_secret)}.content", "  }"]
            out.append("  forward_to      = [prometheus.remote_write.cloud.receiver]")
            out.append("}")
            out.append("")
    return "\n".join(out)


class GrafanaCloudTarget(Target):
    name = "grafana-cloud"

    def config_errors(self, hub: Any) -> list[str]:
        if not hub.public_url:
            return ["hub.public_url: required for target grafana-cloud (Grafana Cloud's Alertmanager must reach alert-relay over the internet)"]
        return []

    def relay_endpoint(self, hub: Any) -> tuple[str, dict[str, Any]]:
        return hub.public_url, {"authorization": {"type": "Bearer", "credentials": TOKEN_PLACEHOLDER}}

    def ingest_alertmanager_url(self, hub: Any) -> str:
        return ""  # the relay reads ALERTMANAGER_URL from its environment (your Grafana Cloud Alertmanager URL)

    def components(self, hub: Any) -> list[tuple[str, str, str]]:
        return [("Grafana Alloy", "alloy", "alloy/config.alloy -> /etc/alloy/config.alloy; env GRAFANA_CLOUD_PROM_URL, GRAFANA_CLOUD_PROM_USER, GRAFANA_CLOUD_API_KEY")]

    def manual_steps(self, hub: Any) -> list[str]:
        return ["## Upload to Grafana Cloud", "",
                f"Replace {TOKEN_PLACEHOLDER} with the value of {hub.ingest_token_env} in a temporary copy of alertmanager.yml (never in generated/), then:", "", "```bash",
                f"mimirtool rules load --address=$GRAFANA_CLOUD_PROM_URL --id=$GRAFANA_CLOUD_PROM_USER --key=$GRAFANA_CLOUD_API_KEY --namespace={RULES_NAMESPACE} prometheus/rules/hub.rules.yml",
                "mimirtool alertmanager load --address=$GRAFANA_CLOUD_AM_URL --id=$GRAFANA_CLOUD_AM_USER --key=$GRAFANA_CLOUD_API_KEY /tmp/alertmanager.yml",
                "rm /tmp/alertmanager.yml", "```", "",
                "cortextool accepts the same arguments. Restart Alloy after alloy/config.alloy changes, and reload the relay as for self-hosted.", ""]

    def render(self, hub: Any, common: Rendered) -> dict[str, str]:
        return {"alloy/config.alloy": alloy_config(hub, common)}

    # --- deploy: upload rules and Alertmanager config ---
