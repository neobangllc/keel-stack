from __future__ import annotations

import pathlib
from typing import Any

import yaml

from ..config import parse_duration_days


def _base_service(
    mem_limit: str,
    network: str,
    healthcheck: dict[str, Any],
    extra: dict[str, Any],
) -> dict[str, Any]:
    svc: dict[str, Any] = {
        "restart": "unless-stopped",
        "mem_limit": mem_limit,
        "logging": {
            "driver": "json-file",
            "options": {
                "max-size": "20m",
                "max-file": "3",
            },
        },
        "healthcheck": healthcheck,
        "networks": [network],
    }
    svc.update(extra)
    return svc


def _hc(test: list[str], interval: str = "30s", timeout: str = "5s", retries: int = 3, start_period: str = "15s") -> dict[str, Any]:
    return {
        "test": test,
        "interval": interval,
        "timeout": timeout,
        "retries": retries,
        "start_period": start_period,
    }


def _alert_relay_service(n_cfg: dict[str, Any], net_name: str, bind: str, context: str) -> dict[str, Any]:
    relay_env: dict[str, str] = {
        "ALERT_RELAY_CONFIG": "/etc/alert-relay/config.json",
        "ALERT_RELAY_PORT": "9095",
        "ALERT_WEBHOOK_URL": "${ALERT_WEBHOOK_URL:-}",
        "ALERT_WEBHOOK_FALLBACK": "${ALERT_WEBHOOK_FALLBACK:-}",
        "FEISHU_SIGN_SECRET": "${FEISHU_SIGN_SECRET:-}",
        "PAGERDUTY_ROUTING_KEY": "${PAGERDUTY_ROUTING_KEY:-}",
        "DEADMAN_HEARTBEAT_URL": "${DEADMAN_HEARTBEAT_URL:-}",
        # Shared secret for /webhook/* (Sentry sends it as ?token=). Empty = no auth.
        "ALERT_RELAY_WEBHOOK_TOKEN": "${ALERT_RELAY_WEBHOOK_TOKEN:-}",
    }
    for env_name in sorted(set((n_cfg.get("routes") or {}).values())):
        relay_env[env_name] = f"${{{env_name}:-}}"
    return _base_service(
        mem_limit=str(n_cfg["relay_mem_limit"]),
        network=net_name,
        healthcheck=_hc(
            ["CMD", "python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9095/healthz', timeout=3)"]
        ),
        extra={
            "build": {
                "context": context,
            },
            "environment": relay_env,
            "ports": [f"{bind}:{n_cfg['relay_port']}:9095"],
            "volumes": [
                "./alert-relay/config.json:/etc/alert-relay/config.json:ro",
            ],
        },
    )


# Alertmanager authenticates to alert-relay with ALERT_RELAY_WEBHOOK_TOKEN. Its
# config file cannot read environment variables, so the token is written to a
# file inside the container at start (never to generated/) and referenced via
# http_config.authorization.credentials_file.
RELAY_TOKEN_FILE = "/tmp/alert-relay-token"


def _alertmanager_service(net_name: str) -> dict[str, Any]:
    start = (
        f'printf "%s" "$${{ALERT_RELAY_WEBHOOK_TOKEN:-}}" > {RELAY_TOKEN_FILE} && '
        "exec /bin/alertmanager --config.file=/etc/alertmanager/alertmanager.yml --storage.path=/alertmanager"
    )
    return _base_service(
        mem_limit="128m",
        network=net_name,
        healthcheck=_hc(["CMD", "wget", "-q", "--spider", "http://127.0.0.1:9093/-/healthy"]),
        extra={
            "image": "prom/alertmanager:v0.27.0",
            "entrypoint": ["/bin/sh", "-c"],
            "command": [start],
            "environment": {"ALERT_RELAY_WEBHOOK_TOKEN": "${ALERT_RELAY_WEBHOOK_TOKEN:-}"},
            "volumes": [
                "./alertmanager/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro",
            ],
        },
    )


def render_compose_yaml(eff: dict[str, Any], base_dir: pathlib.Path, alert_relay_context: str = "./alert-relay-src") -> str:
    net_cfg = eff["network"]
    bind = str(net_cfg["bind_address"])
    net_name = str(net_cfg["docker_network"])
    ext_net = bool(net_cfg.get("external_network", False))

    otel_cfg = eff["otel"]
    graf_cfg = eff["grafana"]
    m_cfg = eff["metrics"]
    t_cfg = eff["traces"]
    l_cfg = eff["logs"]
    e_cfg = eff["errors"]
    p_cfg = eff["probes"]
    n_cfg = eff["notify"]
    col_cfg = eff["collectors"]
    ing_cfg = eff["ingress"]

    services: dict[str, Any] = {}
    volumes: dict[str, Any] = {}

    if eff.get("mode") == "hosted":
        # Hosted-only: every capability is a hosted service; alert-relay turns Sentry alerts into Feishu cards.
        return _compose_doc(eff, {"alert-relay": _alert_relay_service(n_cfg, net_name, bind, alert_relay_context)}, {}, net_name, ext_net)

    # ------------------------------------------------------------------
    # 1. Core Data Bus: OpenTelemetry Collector
    # ------------------------------------------------------------------
    otel_bind = "0.0.0.0" if otel_cfg.get("expose_public") else bind
    otel_env: dict[str, str] = {
        "DATADOG_API_KEY": "${DATADOG_API_KEY:-}",
        "HONEYCOMB_API_KEY": "${HONEYCOMB_API_KEY:-}",
        "GRAFANA_CLOUD_OTLP_AUTH": "${GRAFANA_CLOUD_OTLP_AUTH:-}",
        "EXTERNAL_METRICS_AUTH_HEADER": "${EXTERNAL_METRICS_AUTH_HEADER:-}",
        "EXTERNAL_TRACES_AUTH_HEADER": "${EXTERNAL_TRACES_AUTH_HEADER:-}",
        "EXTERNAL_LOGS_AUTH_HEADER": "${EXTERNAL_LOGS_AUTH_HEADER:-}",
        "ALIYUN_SLS_ACCESS_KEY_ID": "${ALIYUN_SLS_ACCESS_KEY_ID:-}",
        "ALIYUN_SLS_ACCESS_KEY_SECRET": "${ALIYUN_SLS_ACCESS_KEY_SECRET:-}",
        "AWS_ACCESS_KEY_ID": "${AWS_ACCESS_KEY_ID:-}",
        "AWS_SECRET_ACCESS_KEY": "${AWS_SECRET_ACCESS_KEY:-}",
    }
    services["otel-collector"] = _base_service(
        mem_limit=str(otel_cfg["mem_limit"]),
        network=net_name,
        healthcheck=_hc(["CMD", "/otelcol-contrib", "--version"]),
        extra={
            "image": str(otel_cfg["image"]),
            "command": ["--config=/etc/otelcol-contrib/config.yaml"],
            "environment": otel_env,
            "ports": [
                f"{otel_bind}:{otel_cfg['grpc_port']}:4317",
                f"{otel_bind}:{otel_cfg['http_port']}:4318",
                f"{bind}:13133:13133",
            ],
            "volumes": [
                "./otel/otel-collector.yaml:/etc/otelcol-contrib/config.yaml:ro",
            ],
        },
    )

    # ------------------------------------------------------------------
    # 2. Slot 1: Metrics (VictoriaMetrics + vmalert OR Prometheus + Alertmanager)
    # ------------------------------------------------------------------
    m_prov = m_cfg["provider"]
    if m_prov == "victoriametrics":
        volumes["vm_data"] = {}
        services["victoriametrics"] = _base_service(
            mem_limit=str(m_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "/victoria-metrics-prod", "--version"]),
            extra={
                "image": "victoriametrics/victoria-metrics:v1.106.1",
                "command": [
                    "--storageDataPath=/storage",
                    f"--retentionPeriod={m_cfg['retention']}",
                    "--promscrape.config=/etc/victoriametrics/scrape.yml",
                    "--httpListenAddr=:8428",
                    "--selfScrapeInterval=15s",
                ],
                "ports": [f"{bind}:{m_cfg['port']}:8428"],
                "volumes": [
                    "vm_data:/storage",
                    "./metrics/scrape.yml:/etc/victoriametrics/scrape.yml:ro",
                ],
            },
        )
        services["alertmanager"] = _alertmanager_service(net_name)
        services["vmalert"] = _base_service(
            mem_limit=str(m_cfg["vmalert_mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "/vmalert-prod", "--version"]),
            extra={
                "image": "victoriametrics/vmalert:v1.106.1",
                "command": [
                    "--rule=/etc/vmalert/rules.yml",
                    "--datasource.url=http://victoriametrics:8428",
                    "--notifier.url=http://alertmanager:9093",
                    "--remoteWrite.url=http://victoriametrics:8428",
                    "--remoteRead.url=http://victoriametrics:8428",
                    "--evaluationInterval=30s",
                    "--httpListenAddr=:8880",
                ],
                "depends_on": ["victoriametrics", "alertmanager"],
                "volumes": [
                    "./alerts/rules.yml:/etc/vmalert/rules.yml:ro",
                ],
            },
        )
    elif m_prov == "prometheus":
        volumes["prom_data"] = {}
        services["prometheus"] = _base_service(
            mem_limit=str(m_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "wget", "-q", "--spider", "http://127.0.0.1:9090/-/healthy"]),
            extra={
                "image": "prom/prometheus:v2.55.1",
                "command": [
                    "--config.file=/etc/prometheus/prometheus.yml",
                    "--storage.tsdb.path=/prometheus",
                    f"--storage.tsdb.retention.time={m_cfg['retention']}",
                    "--web.enable-remote-write-receiver",
                    "--enable-feature=exemplar-storage",
                ],
                "ports": [f"{bind}:{m_cfg['port']}:9090"],
                "volumes": [
                    "prom_data:/prometheus",
                    "./prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro",
                    "./alerts/rules.yml:/etc/prometheus/rules.yml:ro",
                ],
            },
        )
        services["alertmanager"] = _alertmanager_service(net_name)

    # ------------------------------------------------------------------
    # 3. Slot 2: Traces (Tempo OR Jaeger; cloud/none skip local container)
    # ------------------------------------------------------------------
    t_prov = t_cfg["provider"]
    if t_prov == "tempo":
        volumes["tempo_data"] = {}
        services["tempo"] = _base_service(
            mem_limit=str(t_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "/tempo", "-version"]),
            extra={
                "image": "grafana/tempo:2.6.1",
                "command": ["-config.file=/etc/tempo/tempo.yaml"],
                "ports": [f"{bind}:{t_cfg['port']}:3200"],
                "volumes": [
                    "tempo_data:/var/tempo",
                    "./tempo/tempo.yaml:/etc/tempo/tempo.yaml:ro",
                ],
            },
        )
    elif t_prov == "jaeger":
        volumes["jaeger_data"] = {}
        services["jaeger"] = _base_service(
            mem_limit=str(t_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "/go/bin/all-in-one-linux", "version"]),
            extra={
                "image": "jaegertracing/all-in-one:1.62.0",
                "environment": {
                    "COLLECTOR_OTLP_ENABLED": "true",
                    "SPAN_STORAGE_TYPE": "badger",
                    "BADGER_EPHEMERAL": "false",
                    "BADGER_DIRECTORY_VALUE": "/badger/data",
                    "BADGER_DIRECTORY_KEY": "/badger/key",
                    "BADGER_SPAN_STORE_TTL": f"{parse_duration_days(str(t_cfg['retention'])) * 24}h",
                },
                "ports": [f"{bind}:16686:16686"],
                "volumes": ["jaeger_data:/badger"],
            },
        )

    # ------------------------------------------------------------------
    # 4. Slot 3: Logs (Loki OR ClickHouse; cloud/none skip local container)
    # ------------------------------------------------------------------
    l_prov = l_cfg["provider"]
    if l_prov == "loki":
        volumes["loki_data"] = {}
        services["loki"] = _base_service(
            mem_limit=str(l_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "wget", "-q", "--spider", "http://127.0.0.1:3100/ready"], start_period="25s"),
            extra={
                "image": "grafana/loki:3.2.1",
                "command": ["-config.file=/etc/loki/loki.yaml"],
                "ports": [f"{bind}:{l_cfg['port']}:3100"],
                "volumes": [
                    "loki_data:/loki",
                    "./loki/loki.yaml:/etc/loki/loki.yaml:ro",
                ],
            },
        )
    elif l_prov == "clickhouse":
        volumes["clickhouse_data"] = {}
        services["clickhouse"] = _base_service(
            mem_limit=str(l_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "wget", "-q", "--spider", "http://127.0.0.1:8123/ping"]),
            extra={
                "image": "clickhouse/clickhouse-server:24.8-alpine",
                "environment": {
                    "CLICKHOUSE_DB": "otel",
                    "CLICKHOUSE_DEFAULT_ACCESS_MANAGEMENT": "1",
                },
                "ports": [f"{bind}:8123:8123"],
                "volumes": ["clickhouse_data:/var/lib/clickhouse"],
            },
        )

    # ------------------------------------------------------------------
    # 5. Slot 4: Errors (GlitchTip: web + worker + postgres + redis)
    # ------------------------------------------------------------------
    if e_cfg["provider"] == "glitchtip":
        volumes["glitchtip_pg_data"] = {}
        volumes["glitchtip_uploads"] = {}
        gt_env = {
            "DATABASE_URL": "postgres://glitchtip:${GLITCHTIP_DB_PASSWORD:-glitchtip}@glitchtip-postgres:5432/glitchtip",
            "SECRET_KEY": "${GLITCHTIP_SECRET_KEY:-change-me-glitchtip-secret-key}",
            "PORT": "8000",
            "EMAIL_URL": "${GLITCHTIP_EMAIL_URL:-consolemail://}",
            "GLITCHTIP_DOMAIN": "${GLITCHTIP_DOMAIN:-http://127.0.0.1:8000}",
            "DEFAULT_FROM_EMAIL": "keel-stack@localhost",
            "CELERY_WORKER_AUTOSCALE": "1,2",
            "REDIS_URL": "redis://glitchtip-redis:6379/0",
            "GLITCHTIP_MAX_EVENT_LIFE_DAYS": str(int(e_cfg.get("retention_days", 30))),
        }
        services["glitchtip-postgres"] = _base_service(
            mem_limit=str(e_cfg["postgres_mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD-SHELL", "pg_isready -U glitchtip -d glitchtip"]),
            extra={
                "image": "postgres:16-alpine",
                "environment": {
                    "POSTGRES_USER": "glitchtip",
                    "POSTGRES_PASSWORD": "${GLITCHTIP_DB_PASSWORD:-glitchtip}",
                    "POSTGRES_DB": "glitchtip",
                },
                "volumes": ["glitchtip_pg_data:/var/lib/postgresql/data"],
            },
        )
        services["glitchtip-redis"] = _base_service(
            mem_limit=str(e_cfg["redis_mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "redis-cli", "ping"]),
            extra={
                "image": "redis:7-alpine",
                "command": ["redis-server", "--save", "", "--appendonly", "no"],
            },
        )
        services["glitchtip-web"] = _base_service(
            mem_limit=str(e_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(
                ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/_health/', timeout=5)"],
                start_period="40s",
            ),
            extra={
                "image": "glitchtip/glitchtip:v4.2",
                "depends_on": ["glitchtip-postgres", "glitchtip-redis"],
                "environment": gt_env,
                "ports": [f"{bind}:{e_cfg['port']}:8000"],
                "volumes": ["glitchtip_uploads:/code/uploads"],
            },
        )
        services["glitchtip-worker"] = _base_service(
            mem_limit=str(e_cfg["worker_mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "celery", "-A", "glitchtip", "inspect", "ping"], start_period="40s"),
            extra={
                "image": "glitchtip/glitchtip:v4.2",
                "command": ["./bin/run-celery-with-beat.sh"],
                "depends_on": ["glitchtip-postgres", "glitchtip-redis"],
                "environment": gt_env,
                "volumes": ["glitchtip_uploads:/code/uploads"],
            },
        )

    # ------------------------------------------------------------------
    # 6. Slot 5: Synthetic Probes (Blackbox OR Uptime Kuma)
    # ------------------------------------------------------------------
    if p_cfg["provider"] == "blackbox":
        services["blackbox"] = _base_service(
            mem_limit=str(p_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "wget", "-q", "--spider", "http://127.0.0.1:9115/health"]),
            extra={
                "image": "prom/blackbox-exporter:v0.25.0",
                "command": ["--config.file=/etc/blackbox_exporter/config.yml"],
                "ports": [f"{bind}:{p_cfg['port']}:9115"],
                "volumes": ["./blackbox/blackbox.yml:/etc/blackbox_exporter/config.yml:ro"],
            },
        )
    elif p_cfg["provider"] == "uptime-kuma":
        volumes["uptime_kuma_data"] = {}
        services["uptime-kuma"] = _base_service(
            mem_limit=str(p_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "node", "extra/healthcheck.js"], start_period="30s"),
            extra={
                "image": "louislam/uptime-kuma:1.23.15",
                "ports": [f"{bind}:3001:3001"],
                "volumes": ["uptime_kuma_data:/app/data"],
            },
        )

    # ------------------------------------------------------------------
    # 7. Slot 6: Alert Relay (Feishu / Slack / PagerDuty / Webhook + Dead-Man's-Switch)
    # ------------------------------------------------------------------
    if n_cfg["provider"] != "alertmanager":
        services["alert-relay"] = _alert_relay_service(n_cfg, net_name, bind, alert_relay_context)

    # ------------------------------------------------------------------
    # 8. Presentation Bus: Grafana (100% GitOps Provisioned)
    # ------------------------------------------------------------------
    if graf_cfg.get("enabled", True):
        volumes["grafana_data"] = {}
        services["grafana"] = _base_service(
            mem_limit=str(graf_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "wget", "-q", "--spider", "http://127.0.0.1:3000/api/health"], start_period="25s"),
            extra={
                "image": str(graf_cfg["image"]),
                "environment": {
                    "GF_SECURITY_ADMIN_USER": "${GRAFANA_ADMIN_USER:-admin}",
                    "GF_SECURITY_ADMIN_PASSWORD": "${GRAFANA_ADMIN_PASSWORD:-change-me-strong-password}",
                    "GF_USERS_ALLOW_SIGN_UP": "false",
                    "GF_ANALYTICS_REPORTING_ENABLED": "false",
                    "GF_ANALYTICS_CHECK_FOR_UPDATES": "false",
                    "GF_SERVER_ROOT_URL": str(net_cfg["public_grafana_url"]),
                    # Interpolated into the alert-relay contact point (provisioning/alerting).
                    "ALERT_RELAY_WEBHOOK_TOKEN": "${ALERT_RELAY_WEBHOOK_TOKEN:-}",
                },
                "ports": [f"{bind}:{graf_cfg['port']}:3000"],
                "volumes": [
                    "grafana_data:/var/lib/grafana",
                    "./grafana/provisioning:/etc/grafana/provisioning:ro",
                    "./grafana/dashboards:/var/lib/grafana/dashboards:ro",
                ],
            },
        )

    # ------------------------------------------------------------------
    # 9. Collectors: cAdvisor (service containers), postgres_exporter, redis_exporter
    # ------------------------------------------------------------------
    if col_cfg.get("cadvisor"):
        services["cadvisor"] = _base_service(
            mem_limit="256m",
            network=net_name,
            healthcheck=_hc(["CMD", "wget", "-q", "--spider", "http://127.0.0.1:8080/healthz"]),
            extra={
                "image": "gcr.io/cadvisor/cadvisor:v0.49.1",
                "command": [
                    "--housekeeping_interval=15s",
                    "--docker_only=true",
                    "--disable_metrics=percpu,sched,tcp,udp,disk,diskIO,hugetlb,referenced_memory,cpu_topology,resctrl",
                ],
                "volumes": [
                    "/:/rootfs:ro",
                    "/var/run:/var/run:ro",
                    "/sys:/sys:ro",
                    "/var/lib/docker/:/var/lib/docker:ro",
                ],
            },
        )

    if col_cfg.get("postgres"):
        services["postgres-exporter"] = _base_service(
            mem_limit="128m",
            network=net_name,
            healthcheck=_hc(["CMD", "wget", "-q", "--spider", "http://127.0.0.1:9187/healthz"]),
            extra={
                "image": "prometheuscommunity/postgres-exporter:v0.16.0",
                "environment": {
                    "DATA_SOURCE_NAME": "${POSTGRES_EXPORTER_DSN:-postgresql://readonly:password@host.docker.internal:5432/postgres?sslmode=disable}",
                },
                "extra_hosts": ["host.docker.internal:host-gateway"],
            },
        )

    if col_cfg.get("redis"):
        services["redis-exporter"] = _base_service(
            mem_limit="128m",
            network=net_name,
            healthcheck=_hc(["CMD", "/redis_exporter", "--version"]),
            extra={
                "image": "oliver006/redis_exporter:v1.66.0",
                "environment": {
                    "REDIS_ADDR": "${REDIS_EXPORTER_ADDR:-redis://host.docker.internal:6379}",
                    "REDIS_PASSWORD": "${REDIS_EXPORTER_PASSWORD:-}",
                },
                "extra_hosts": ["host.docker.internal:host-gateway"],
            },
        )

    # ------------------------------------------------------------------
    # 10. Optional Secure Ingress: Caddy (HTTPS + Bearer Token Auth)
    # ------------------------------------------------------------------
    if ing_cfg["provider"] == "caddy":
        volumes["caddy_data"] = {}
        volumes["caddy_config"] = {}
        services["caddy"] = _base_service(
            mem_limit=str(ing_cfg["mem_limit"]),
            network=net_name,
            healthcheck=_hc(["CMD", "caddy", "version"]),
            extra={
                "image": "caddy:2.8.4-alpine",
                "environment": {
                    "OTLP_BEARER_TOKEN": "${OTLP_BEARER_TOKEN:-change-me-otlp-token}",
                    "PROMQL_BEARER_TOKEN": "${PROMQL_BEARER_TOKEN:-change-me-promql-token}",
                },
                "ports": [
                    "80:80",
                    "443:443",
                ],
                "volumes": [
                    "./caddy/Caddyfile:/etc/caddy/Caddyfile:ro",
                    "caddy_data:/data",
                    "caddy_config:/config",
                ],
            },
        )

    return _compose_doc(eff, services, volumes, net_name, ext_net)


def _compose_doc(eff: dict[str, Any], services: dict[str, Any], volumes: dict[str, Any], net_name: str, ext_net: bool) -> str:
    net_spec: dict[str, Any] = {"external": True} if ext_net else {"driver": "bridge"}

    doc: dict[str, Any] = {
        "name": str(eff["name"]),
        "services": services,
        "networks": {
            net_name: net_spec,
        },
    }
    if volumes:
        doc["volumes"] = volumes

    header = "# Generated by keel-stack (`keel-stack sync`). Do not edit manually.\n"
    return header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=False)
