from __future__ import annotations

from typing import Any

import yaml

from ..config import parse_duration_days


def render_otel_collector_yaml(eff: dict[str, Any]) -> str:
    otel = eff["otel"]
    metrics_cfg = eff["metrics"]
    traces_cfg = eff["traces"]
    logs_cfg = eff["logs"]
    ext = eff.get("extensions") or {}

    limit_mib = int(otel["memory_limiter_mib"])
    spike_mib = max(32, min(limit_mib // 4, 128))

    extensions: dict[str, Any] = {
        "health_check": {
            "endpoint": "0.0.0.0:13133",
        },
    }

    receivers: dict[str, Any] = {
        "otlp": {
            "protocols": {
                "grpc": {"endpoint": "0.0.0.0:4317"},
                "http": {"endpoint": "0.0.0.0:4318"},
            }
        }
    }

    processors: dict[str, Any] = {
        "memory_limiter": {
            "check_interval": "1s",
            "limit_mib": limit_mib,
            "spike_limit_mib": spike_mib,
        },
        "batch": {
            "timeout": "5s",
            "send_batch_size": 1024,
        },
        # Align OTel resource `service.name` -> metric attribute `service`
        # so keel Contract A rules (`http_server_requests_total{service="..."}`) match automatically.
        "transform/service_label": {
            "error_mode": "ignore",
            "metric_statements": [
                {
                    "context": "datapoint",
                    "statements": [
                        'set(attributes["service"], resource.attributes["service.name"]) where attributes["service"] == nil and resource.attributes["service.name"] != nil',
                    ],
                }
            ],
        },
    }

    # Cardinality Guard (Metrics pipeline ONLY; preserved in Traces & Logs)
    cg = otel["cardinality_guard"]
    if cg.get("enabled", True):
        drop_attrs = list(cg.get("drop_attributes") or [])
        processors["attributes/cardinality_guard"] = {
            "actions": [{"key": attr, "action": "delete"} for attr in drop_attrs]
        }

    # PII Scrubbing (Traces & Logs pipelines)
    pii = otel["pii_scrub"]
    if pii.get("enabled", True):
        redact_keys = list(pii.get("redact_keys") or [])
        trace_stmts: list[str] = []
        log_stmts: list[str] = []
        for key in redact_keys:
            k_esc = key.replace('"', '\\"')
            trace_stmts.append(f'set(attributes["{k_esc}"], "[REDACTED]") where attributes["{k_esc}"] != nil')
            trace_stmts.append(
                f'set(attributes["http.request.header.{k_esc}"], "[REDACTED]") where attributes["http.request.header.{k_esc}"] != nil'
            )
            trace_stmts.append(
                f'set(attributes["http.response.header.{k_esc}"], "[REDACTED]") where attributes["http.response.header.{k_esc}"] != nil'
            )
            log_stmts.append(f'set(attributes["{k_esc}"], "[REDACTED]") where attributes["{k_esc}"] != nil')
        processors["transform/pii_scrub"] = {
            "error_mode": "ignore",
            "trace_statements": [{"context": "span", "statements": trace_stmts}],
            "log_statements": [{"context": "log", "statements": log_stmts}],
        }

    # Tail Sampling (Traces pipeline)
    ts = otel["tail_sampling"]
    if ts.get("enabled", True):
        processors["tail_sampling"] = {
            "decision_wait": str(ts.get("decision_wait", "10s")),
            "num_traces": 50000,
            "expected_new_traces_per_sec": 500,
            "policies": [
                {
                    "name": "keep-errors",
                    "type": "status_code",
                    "status_code": {"status_codes": ["ERROR"]},
                },
                {
                    "name": "keep-http-5xx",
                    "type": "numeric_attribute",
                    "numeric_attribute": {
                        "key": "http.response.status_code",
                        "min_value": 500,
                        "max_value": 599,
                    },
                },
                {
                    "name": "keep-http-5xx-legacy",
                    "type": "numeric_attribute",
                    "numeric_attribute": {
                        "key": "http.status_code",
                        "min_value": 500,
                        "max_value": 599,
                    },
                },
                {
                    "name": "keep-slow-requests",
                    "type": "latency",
                    "latency": {"threshold_ms": int(ts.get("slow_threshold_ms", 1000))},
                },
                {
                    "name": "sample-normal-traffic",
                    "type": "probabilistic",
                    "probabilistic": {"sampling_percentage": float(ts.get("normal_sample_percentage", 10))},
                },
            ],
        }

    exporters: dict[str, Any] = {}
    metrics_exporters: list[str] = []
    traces_exporters: list[str] = []
    logs_exporters: list[str] = []

    # --- Slot 1: Metrics exporter ---
    m_prov = metrics_cfg["provider"]
    if m_prov == "victoriametrics":
        exporters["otlphttp/victoriametrics"] = {
            "metrics_endpoint": "http://victoriametrics:8428/opentelemetry/v1/metrics",
            "tls": {"insecure": True},
        }
        metrics_exporters.append("otlphttp/victoriametrics")
    elif m_prov == "prometheus":
        exporters["prometheusremotewrite/prometheus"] = {
            "endpoint": "http://prometheus:9090/api/v1/write",
            "tls": {"insecure": True},
            "resource_to_telemetry_conversion": {"enabled": True},
        }
        metrics_exporters.append("prometheusremotewrite/prometheus")
    elif m_prov == "aws-amp":
        extensions["sigv4auth"] = {
            "region": str(metrics_cfg.get("aws_region") or "us-east-1"),
            "service": "aps",
        }
        exporters["prometheusremotewrite/aws_amp"] = {
            # No usable default exists (URL embeds the workspace ID); validate_semantics warns.
            "endpoint": str(
                metrics_cfg.get("external_endpoint")
                or f"https://aps-workspaces.{metrics_cfg.get('aws_region') or 'us-east-1'}.amazonaws.com/workspaces/ws-REPLACE-ME/api/v1/remote_write"
            ),
            "auth": {"authenticator": "sigv4auth"},
            "resource_to_telemetry_conversion": {"enabled": True},
        }
        metrics_exporters.append("prometheusremotewrite/aws_amp")
    elif m_prov == "grafana-cloud":
        exporters["otlphttp/grafana_cloud_metrics"] = {
            "endpoint": str(metrics_cfg.get("external_endpoint") or "https://otlp-gateway-prod-us-central-0.grafana.net/otlp"),
            "headers": {"Authorization": "Basic ${env:GRAFANA_CLOUD_OTLP_AUTH}"},
        }
        metrics_exporters.append("otlphttp/grafana_cloud_metrics")
    elif m_prov == "datadog":
        exporters["datadog/metrics"] = {
            "api": {
                "site": str(metrics_cfg.get("datadog_site") or "datadoghq.com"),
                "key": "${env:DATADOG_API_KEY}",
            }
        }
        metrics_exporters.append("datadog/metrics")
    elif m_prov == "otlp-external":
        env_key = str(metrics_cfg.get("external_headers_env") or "EXTERNAL_METRICS_AUTH_HEADER")
        exporters["otlphttp/external_metrics"] = {
            "metrics_endpoint": str(metrics_cfg["external_endpoint"]),
            "headers": {"Authorization": f"${{env:{env_key}}}"},
        }
        metrics_exporters.append("otlphttp/external_metrics")

    # --- Slot 2: Traces exporter ---
    t_prov = traces_cfg["provider"]
    if t_prov == "tempo":
        exporters["otlp/tempo"] = {
            "endpoint": "tempo:4317",
            "tls": {"insecure": True},
        }
        traces_exporters.append("otlp/tempo")
    elif t_prov == "jaeger":
        exporters["otlp/jaeger"] = {
            "endpoint": "jaeger:4317",
            "tls": {"insecure": True},
        }
        traces_exporters.append("otlp/jaeger")
    elif t_prov == "honeycomb":
        exporters["otlp/honeycomb"] = {
            "endpoint": str(traces_cfg.get("external_endpoint") or "api.honeycomb.io:443"),
            "headers": {"x-honeycomb-team": "${env:HONEYCOMB_API_KEY}"},
        }
        traces_exporters.append("otlp/honeycomb")
    elif t_prov == "grafana-cloud":
        exporters["otlphttp/grafana_cloud_traces"] = {
            "endpoint": str(traces_cfg.get("external_endpoint") or "https://otlp-gateway-prod-us-central-0.grafana.net/otlp"),
            "headers": {"Authorization": "Basic ${env:GRAFANA_CLOUD_OTLP_AUTH}"},
        }
        traces_exporters.append("otlphttp/grafana_cloud_traces")
    elif t_prov == "datadog":
        exporters["datadog/traces"] = {
            "api": {
                "site": str(traces_cfg.get("datadog_site") or "datadoghq.com"),
                "key": "${env:DATADOG_API_KEY}",
            }
        }
        traces_exporters.append("datadog/traces")
    elif t_prov == "otlp-external":
        env_key = str(traces_cfg.get("external_headers_env") or "EXTERNAL_TRACES_AUTH_HEADER")
        exporters["otlphttp/external_traces"] = {
            "traces_endpoint": str(traces_cfg["external_endpoint"]),
            "headers": {"Authorization": f"${{env:{env_key}}}"},
        }
        traces_exporters.append("otlphttp/external_traces")

    # --- Slot 3: Logs exporter ---
    l_prov = logs_cfg["provider"]
    if l_prov == "loki":
        exporters["otlphttp/loki"] = {
            "endpoint": "http://loki:3100/otlp",
            "tls": {"insecure": True},
        }
        logs_exporters.append("otlphttp/loki")
    elif l_prov == "clickhouse":
        ttl_days = parse_duration_days(str(logs_cfg.get("retention") or "14d"))
        exporters["clickhouse/logs"] = {
            "endpoint": "tcp://clickhouse:9000?dial_timeout=10s",
            "database": "otel",
            "logs_table_name": "otel_logs",
            "ttl": f"{ttl_days * 24}h",
        }
        logs_exporters.append("clickhouse/logs")
    elif l_prov == "aliyun-sls":
        exporters["alibabacloud_logservice/logs"] = {
            "endpoint": str(logs_cfg.get("external_endpoint") or "cn-hangzhou.log.aliyuncs.com"),
            "project": str(logs_cfg.get("aliyun_project") or "keel-stack"),
            "logstore": str(logs_cfg.get("aliyun_logstore") or "app-logs"),
            "access_key_id": "${env:ALIYUN_SLS_ACCESS_KEY_ID}",
            "access_key_secret": "${env:ALIYUN_SLS_ACCESS_KEY_SECRET}",
        }
        logs_exporters.append("alibabacloud_logservice/logs")
    elif l_prov == "datadog":
        exporters["datadog/logs"] = {
            "api": {
                "site": str(logs_cfg.get("datadog_site") or "datadoghq.com"),
                "key": "${env:DATADOG_API_KEY}",
            }
        }
        logs_exporters.append("datadog/logs")
    elif l_prov == "otlp-external":
        env_key = str(logs_cfg.get("external_headers_env") or "EXTERNAL_LOGS_AUTH_HEADER")
        exporters["otlphttp/external_logs"] = {
            "logs_endpoint": str(logs_cfg["external_endpoint"]),
            "headers": {"Authorization": f"${{env:{env_key}}}"},
        }
        logs_exporters.append("otlphttp/external_logs")

    # Merge user-defined extra OTel exporters & pipeline bindings
    extra_exporters = ext.get("extra_otel_exporters") or {}
    for exp_name, exp_cfg in extra_exporters.items():
        exporters[str(exp_name)] = exp_cfg

    extra_pipes = ext.get("extra_otel_pipelines") or {}
    for name in extra_pipes.get("metrics") or []:
        if name not in metrics_exporters:
            metrics_exporters.append(name)
    for name in extra_pipes.get("traces") or []:
        if name not in traces_exporters:
            traces_exporters.append(name)
    for name in extra_pipes.get("logs") or []:
        if name not in logs_exporters:
            logs_exporters.append(name)

    # Assemble pipelines — memory_limiter MUST be first in every pipeline!
    pipelines: dict[str, Any] = {}

    if metrics_exporters:
        m_procs = ["memory_limiter", "transform/service_label"]
        if cg.get("enabled", True):
            m_procs.append("attributes/cardinality_guard")
        m_procs.append("batch")
        pipelines["metrics"] = {
            "receivers": ["otlp"],
            "processors": m_procs,
            "exporters": metrics_exporters,
        }

    if traces_exporters:
        t_procs = ["memory_limiter"]
        if pii.get("enabled", True):
            t_procs.append("transform/pii_scrub")
        if ts.get("enabled", True):
            t_procs.append("tail_sampling")
        t_procs.append("batch")
        pipelines["traces"] = {
            "receivers": ["otlp"],
            "processors": t_procs,
            "exporters": traces_exporters,
        }

    if logs_exporters:
        l_procs = ["memory_limiter"]
        if pii.get("enabled", True):
            l_procs.append("transform/pii_scrub")
        l_procs.append("batch")
        pipelines["logs"] = {
            "receivers": ["otlp"],
            "processors": l_procs,
            "exporters": logs_exporters,
        }

    doc = {
        "extensions": extensions,
        "receivers": receivers,
        "processors": processors,
        "exporters": exporters,
        "service": {
            "extensions": list(extensions.keys()),
            "telemetry": {
                "metrics": {
                    "address": "0.0.0.0:8888",
                }
            },
            "pipelines": pipelines,
        },
    }
    header = "# Generated by keel-stack (`keel-stack sync`). Do not edit manually.\n"
    return header + yaml.safe_dump(doc, sort_keys=False, allow_unicode=False)
