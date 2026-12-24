"""Grafana Cloud target: Grafana Cloud hosts Prometheus (Mimir) and Alertmanager.

Locally only Alloy (scraping, remote_write), the exporters and alert-relay run. The rules
and the Alertmanager config are the same files as self-hosted; `keel-stack deploy --yes`
uploads them through the Mimir HTTP API:
  POST $GRAFANA_CLOUD_PROM_URL/config/v1/rules/<namespace>   (one rule group per request)
  POST $GRAFANA_CLOUD_AM_URL/api/v1/alerts                   (Alertmanager configuration)
The relay token is put into the uploaded Alertmanager config in memory only; the rendered
file keeps a placeholder. Endpoint paths follow the Mimir HTTP API (需核实 on Grafana Cloud).
"""
from __future__ import annotations

import base64
import json
import os
import pathlib
import re
import subprocess
import urllib.error
import urllib.request
from typing import Any

import yaml

from ..render import HEADER, RELAY_PORT, SECRETS_DIR, Rendered, ScrapeJob
from .base import GUARDRAILS, Target, compose_secrets, dump, exporter_services, relay_service

TOKEN_PLACEHOLDER = "__ALERT_RELAY_WEBHOOK_TOKEN__"
RULES_NAMESPACE = "keel-stack-hub"
REQUIRED_ENV = ("GRAFANA_CLOUD_PROM_URL", "GRAFANA_CLOUD_PROM_USER", "GRAFANA_CLOUD_AM_URL", "GRAFANA_CLOUD_AM_USER", "GRAFANA_CLOUD_API_KEY")
EXPORTER_ADDR = {"probe": "blackbox:9115", "json_exporter": "json-exporter:7979"}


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
        out += [f'local.file "{_ident(sid)}" {{', f'  filename  = "{SECRETS_DIR}/{sid}"', "  is_secret = true", "}", ""]
    n = 0
    for job in common.jobs:
        targets = job.targets
        for t in targets:
            n += 1
            labels = dict(t["labels"])
            params = {k: list(v) for k, v in job.params.items()}
            if job.via:
                labels["instance"] = t["address"]
                labels["__address__"] = EXPORTER_ADDR[job.via]
                params["target"] = [t["address"]]
            else:
                labels["__address__"] = t["address"]
            tgt = ", ".join(f"{_q(k)} = {_q(v)}" for k, v in labels.items())
            out.append(f'prometheus.scrape "{_ident(job.name)}_{n}" {{')
            out.append(f"  job_name        = {_q(job.name)}")
            out.append(f"  targets         = [{{ {tgt} }}]")
            out.append(f"  metrics_path    = {_q(job.metrics_path)}")
            out.append(f"  scrape_interval = {_q(job.interval)}")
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

    def api(self, hub: Any, env: Any) -> dict[str, Any]:
        headers = {}
        if env.env_value("GRAFANA_CLOUD_AM_USER"):
            tok = base64.b64encode(f"{env.env_value('GRAFANA_CLOUD_AM_USER')}:{env.env_value('GRAFANA_CLOUD_API_KEY')}".encode()).decode()
            headers = {"Authorization": f"Basic {tok}"}
        # Prometheus targets are not exposed by Grafana Cloud: doctor checks Alloy's scrape status there instead.
        return {"alertmanager": env.env_value("GRAFANA_CLOUD_AM_URL").rstrip("/") + "/alertmanager", "alertmanager_headers": headers,
                "alertmanager_ready": "/api/v2/status", "prometheus": ""}

    def ingest_alertmanager_url(self, hub: Any) -> str:
        return ""  # the relay reads ALERTMANAGER_URL (set in Compose from GRAFANA_CLOUD_AM_URL)

    def render(self, hub: Any, common: Rendered) -> dict[str, str]:
        files = {"alloy/config.alloy": alloy_config(hub, common)}
        secrets = sorted({j.basic_auth.get("password_secret") for j in common.jobs if j.basic_auth} | {j.bearer_secret for j in common.jobs if j.bearer_secret})
        relay = relay_service(hub, {
            "ALERTMANAGER_URL": "${GRAFANA_CLOUD_AM_URL:?set GRAFANA_CLOUD_AM_URL}/alertmanager",
            "ALERTMANAGER_USERNAME": "${GRAFANA_CLOUD_AM_USER:?set GRAFANA_CLOUD_AM_USER}",
            "ALERTMANAGER_PASSWORD": "${GRAFANA_CLOUD_API_KEY:?set GRAFANA_CLOUD_API_KEY}",
        })
        services: dict[str, Any] = {
            "alloy": {
                **GUARDRAILS,
                "image": "grafana/alloy:v1.5.1",
                "command": ["run", "--server.http.listen-addr=0.0.0.0:12345", "--storage.path=/var/lib/alloy/data", "/etc/alloy/config.alloy"],
                "environment": {k: f"${{{k}:?set {k}}}" for k in ("GRAFANA_CLOUD_PROM_URL", "GRAFANA_CLOUD_PROM_USER", "GRAFANA_CLOUD_API_KEY")},
                "volumes": ["./alloy:/etc/alloy:ro", "alloy-data:/var/lib/alloy/data"],
                **({"secrets": secrets} if secrets else {}),
                "ports": ["127.0.0.1:12345:12345"],
                "mem_limit": "256m",
                "healthcheck": {"test": ["CMD", "/bin/sh", "-c", "wget -q --spider http://127.0.0.1:12345/-/ready || exit 1"], "interval": "30s", "timeout": "5s", "retries": 3},
            },
            **exporter_services(common),
            "alert-relay": relay,
        }
        all_secrets = secrets + [s for svc in services.values() for s in svc.get("secrets", [])]
        compose = {"name": f"keel-hub-{hub.name}", "services": services, "secrets": compose_secrets(all_secrets, common, hub) if all_secrets else {},
                   "volumes": {"alloy-data": {}, "relay-state": {}}}
        if not compose["secrets"]:
            compose.pop("secrets")
        files["docker-compose.yml"] = dump(compose, HEADER + "\n# Grafana Cloud target. Upload rules + Alertmanager config and start: keel-stack deploy --yes")
        return files

    # --- deploy: upload rules and Alertmanager config ---
    def deploy(self, hub: Any, out_dir: pathlib.Path, yes: bool) -> int:
        from ...credentials import Credentials

        env = Credentials(None, hub.base_dir)
        missing = [k for k in REQUIRED_ENV if not env.env_value(k)]
        token = env.env_value(hub.relay_token_env)
        if not token:
            missing.append(hub.relay_token_env)
        rules = yaml.safe_load((out_dir / "prometheus/rules/hub.rules.yml").read_text(encoding="utf-8"))
        am_text = (out_dir / "alertmanager/alertmanager.yml").read_text(encoding="utf-8")
        groups = rules.get("groups") or []
        prom = env.env_value("GRAFANA_CLOUD_PROM_URL").rstrip("/")
        am = env.env_value("GRAFANA_CLOUD_AM_URL").rstrip("/")
        print(f"plan: upload {len(groups)} rule group(s) to {prom or '$GRAFANA_CLOUD_PROM_URL'}/config/v1/rules/{RULES_NAMESPACE}")
        print(f"plan: upload Alertmanager config to {am or '$GRAFANA_CLOUD_AM_URL'}/api/v1/alerts (relay {hub.public_url})")
        print(f"plan: start Alloy, exporters and alert-relay with docker compose ({out_dir / 'docker-compose.yml'})")
        if missing:
            print("missing environment variables: " + ", ".join(missing))
            return 0 if not yes else 1
        if not yes:
            print("dry-run: add --yes to upload and start")
            return 0
        failed = 0
        for g in groups:
            code, body = _post(f"{prom}/config/v1/rules/{RULES_NAMESPACE}", yaml.safe_dump(g, sort_keys=False).encode(), env.env_value("GRAFANA_CLOUD_PROM_USER"), env.env_value("GRAFANA_CLOUD_API_KEY"))
            ok = 200 <= code < 300
            failed += 0 if ok else 1
            print(f"  {'✓' if ok else '✗'} rule group {g['name']}: HTTP {code} {body[:120] if not ok else ''}")
        am_payload = yaml.safe_dump({"alertmanager_config": am_text.replace(TOKEN_PLACEHOLDER, token), "template_files": {}}, sort_keys=False).encode()
        code, body = _post(f"{am}/api/v1/alerts", am_payload, env.env_value("GRAFANA_CLOUD_AM_USER"), env.env_value("GRAFANA_CLOUD_API_KEY"))
        ok = 200 <= code < 300
        failed += 0 if ok else 1
        print(f"  {'✓' if ok else '✗'} Alertmanager config: HTTP {code} {body[:120] if not ok else ''}")
        if failed:
            return 1
        if os.environ.get("KEEL_STACK_SKIP_COMPOSE") == "1":
            return 0
        cmd = ["docker", "compose", "-f", str(out_dir / "docker-compose.yml"), "up", "-d", "--build"]
        if (hub.base_dir / ".env").is_file():
            cmd[2:2] = ["--env-file", str(hub.base_dir / ".env")]
        print("$ " + " ".join(cmd))
        return subprocess.call(cmd)


def _post(url: str, data: bytes, user: str, password: str) -> tuple[int, str]:
    auth = base64.b64encode(f"{user}:{password}".encode()).decode()
    req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/yaml", "Authorization": f"Basic {auth}", "User-Agent": "keel-stack-deploy/1"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.getcode(), r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as exc:
        return 0, str(exc)
