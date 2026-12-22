# Pluggable Providers Guide (6 Slots)

Because all SaaS applications only speak standard OTLP (`OTEL_EXPORTER_OTLP_ENDPOINT`) and Sentry SDK (`SENTRY_DSN`), switching any backend in `stack.yml` requires **zero application code changes**. Simply edit `stack.yml` and run `keel-stack sync && keel-stack up`.

## 1. `metrics` Slot

| Provider | Local Container? | Notes |
| --- | --- | --- |
| `victoriametrics` (default) | Yes (`victoriametrics` + `vmalert` + `alertmanager`) | Single binary, low RAM, `30d` default retention |
| `prometheus` | Yes (`prometheus` + `alertmanager`) | Native PromQL + remote-write receiver + exemplar storage |
| `aws-amp` | No | OTel Collector exports via `prometheusremotewrite` + `sigv4auth`. Set `metrics.external_endpoint` to your workspace remote_write URL (`https://aps-workspaces.<aws_region>.amazonaws.com/workspaces/<workspace-id>/api/v1/remote_write`). Without it `keel-stack sync`/`check` warn and render a `ws-REPLACE-ME` placeholder. |
| `grafana-cloud` | No | OTel Collector exports via `otlphttp` (`GRAFANA_CLOUD_OTLP_AUTH`). Defaults to the `prod-us-central-0` gateway; set `metrics.external_endpoint` to your stack's OTLP gateway for other regions. |
| `datadog` | No | OTel Collector exports via `datadog` exporter (`DATADOG_API_KEY`) |
| `otlp-external` | No | Any OTLP/HTTP endpoint (`metrics.external_endpoint`) |

## 2. `traces` Slot

| Provider | Local Container? | Notes |
| --- | --- | --- |
| `tempo` (default in `full-oss`) | Yes (`tempo`) | Single-node local blocks, `7d` default retention, linked to Loki & Metrics in Grafana |
| `jaeger` | Yes (`jaeger`) | All-in-one Jaeger with Badger disk storage & TTL |
| `honeycomb` | No | OTLP gRPC to `api.honeycomb.io:443` (`HONEYCOMB_API_KEY`) |
| `grafana-cloud` | No | OTLP HTTP to Grafana Cloud (defaults to `prod-us-central-0`; set `traces.external_endpoint` for other regions) |
| `datadog` | No | Datadog exporter |
| `otlp-external` | No | Any OTLP/HTTP trace endpoint |
| `none` (default in `minimal`) | No | Traces pipeline omitted |

## 3. `logs` Slot

| Provider | Local Container? | Notes |
| --- | --- | --- |
| `loki` (default) | Yes (`loki`) | TSDB v13 + Compactor retention (`14d` default) + OTLP log ingestion + Tempo `trace_id` jump |
| `clickhouse` | Yes (`clickhouse`) | ClickHouse server + OTel ClickHouse exporter with TTL |
| `aliyun-sls` | No | Alibaba Cloud SLS exporter (`ALIYUN_SLS_ACCESS_KEY_ID` / `SECRET`) |
| `datadog` | No | Datadog logs exporter |
| `otlp-external` | No | Any OTLP/HTTP log endpoint |
| `none` | No | Logs pipeline omitted |

## 4. `errors` Slot

| Provider | Local Container? | Notes |
| --- | --- | --- |
| `glitchtip` (default in `full-oss`) | Yes (`web`, `worker`, `postgres`, `redis`) | 100% Sentry SDK compatible, lightweight (~1.3GB total vs 16GB+ self-hosted Sentry) |
| `sentry-saas` | No | Points apps to your `SENTRY_DSN` secret |
| `sentry-external` | No | Points apps to an existing self-hosted Sentry/GlitchTip cluster |
| `none` (default in `minimal`) | No | No error tracking container |

## 5. `probes` Slot

| Provider | Local Container? | Notes |
| --- | --- | --- |
| `blackbox` (default) | Yes (`blackbox`) | HTTP 2xx, latency, TCP, TLS cert expiry (< 14d warning) |
| `uptime-kuma` | Yes (`uptime-kuma`) | Visual status-page & uptime monitor UI on port `3001` |
| `none` | No | Disables synthetic probe container |

## 6. `notify` Slot

| Provider | Local Container? | Notes |
| --- | --- | --- |
| `feishu` (default) | Yes (`alert-relay`) | Interactive cards with 5m Grafana/Loki/Tempo + Runbook buttons, HMAC-SHA256 signing, strict `code==0` check, retries & fallback |
| `slack` | Yes (`alert-relay`) | Slack Block Kit cards with deep links, retries & fallback |
| `pagerduty` | Yes (`alert-relay`) | PagerDuty Events API v2 (`PAGERDUTY_ROUTING_KEY`) |
| `webhook` | Yes (`alert-relay`) | Structured JSON webhook payload with deep links & metadata |
| `alertmanager` | Alertmanager only | Raw Alertmanager webhook delivery without `alert-relay` |

## Example: Migrating From OSS to Cloud-Hybrid

See [`examples/cloud-hybrid.stack.yml`](../examples/cloud-hybrid.stack.yml). You keep the local OTel Collector for cardinality protection, PII redaction, and tail sampling while forwarding to Grafana Cloud, Honeycomb, Aliyun SLS, or Datadog.
