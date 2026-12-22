# Configuration Reference (`stack.yml`)

`keel-stack` uses a single declarative configuration file at the repository root: `stack.yml`, validated by the Draft-07 JSON Schema at [`.keel-stack/schema.json`](../.keel-stack/schema.json).

Add this comment to line 1 of `stack.yml` for IDE autocompletion and inline validation:

```yaml
# yaml-language-server: $schema=.keel-stack/schema.json
version: 1
```

## Built-In Presets

Presets are applied in order before explicit overrides in `stack.yml`:

| Preset | Footprint | What it enables |
| --- | --- | --- |
| `minimal` | Smallest local stack | OTel Collector + VictoriaMetrics + vmalert + Alertmanager + Loki + Grafana + cAdvisor (service containers) + Blackbox + Feishu `alert-relay` |
| `full-oss` | Full local OSS stack | Everything in `minimal` + Tempo (7d) + GlitchTip (web, worker, Postgres, Redis) |
| `cloud-hybrid` | 1C2G | Local OTel Collector (cardinality guard, PII scrub, tail sampling) + Grafana, with storage slots pointed at external OTLP/SaaS endpoints |
| `saas-pg-redis` | Add-on | Enables `postgres_exporter`, `redis_exporter`, and Cron/Worker heartbeat stale alerting |
| `secure-ingress` | Add-on | Enables Caddy reverse proxy with automatic HTTPS + Bearer token auth for OTLP & PromQL |

## Top-Level Sections

- **`version`**: Must be `1`.
- **`name`**: Project identifier (used as Docker Compose project name).
- **`presets`**: List of built-in presets to compose. Leave it out (or write `presets: []`) and declare `providers:` without any self-hosted slot (`metrics`, `traces`, `logs`, `errors`, `probes`, `grafana`, `otel`, `collectors`, `ingress`) to run in **hosted-only mode**: `keel-stack sync` then renders only alert-relay (its Compose service, config and build context) and the health catalog. A stack.yml with neither `presets` nor `providers` still defaults to `minimal`.
- **`network`**:
  - `bind_address` (default `127.0.0.1`): Host interface for local ports. Setting `0.0.0.0` without Caddy is flagged by `keel-stack check`.
  - `docker_network` (default `keel-stack-net`) & `external_network` (default `false`).
  - `public_grafana_url`, `public_promql_url`, `public_otlp_url`: Public URLs used in deep links and `keel-stack status`.
- **`ingress`**:
  - `provider`: `none` | `caddy`
  - `domain`, `tls_email`, `auth_otlp`, `auth_promql`, `expose_alert_relay_healthz`, `mem_limit`
- **`otel`**:
  - `mem_limit` (default `512m`), `memory_limiter_mib` (default `384`, must be `< mem_limit`)
  - `cardinality_guard`: `{ enabled: true, drop_attributes: [...] }`
  - `pii_scrub`: `{ enabled: true, redact_keys: [...] }`
  - `tail_sampling`: `{ enabled: true, decision_wait: 10s, slow_threshold_ms: 1000, normal_sample_percentage: 10 }`
- **`metrics` / `traces` / `logs` / `errors` / `probes` / `notify`**: See [Providers Guide](providers.md).
- **`collectors`**:
  - `cadvisor`, `postgres`, `redis`, `cron_heartbeat`, `cron_max_age_seconds` (`node_exporter` is deprecated and ignored: host monitoring is out of scope)
- **`services`**: List of onboarded SaaS services (`name`, `health_url`, `ready_url`, `metrics_scrape_target`, `alert_route`, `runbook_url`, `keel_alert_rules`, `slo`).
- **`health_sources`**: health.yml files from many service repos at once (files, directories or globs relative to `stack.yml`, e.g. `../services/*/ops/health.yml`). Every file found becomes a managed service; files that are missing or have the wrong format version are skipped and listed by `keel-stack plan`. See [health contract §1](health-contract.md#1-where-a-declaration-lives).
- **`extensions`**:
  - `extra_scrape_configs`: Extra Prometheus/VictoriaMetrics scrape jobs
  - `extra_alert_rules_dirs`: Directories of custom `*.yml` alert rule files
  - `extra_dashboards_dirs`: Directories of custom Grafana `*.json` dashboards
  - `extra_otel_exporters` & `extra_otel_pipelines`: Custom OTel Collector exporters attached to `metrics`/`traces`/`logs` pipelines
  - `extra_compose_files`: Additional Compose override files passed automatically by `keel-stack up` / `down` / `check`

## CLI Commands

| Command | Purpose |
| --- | --- |
| `keel-stack init [--preset ...] [--name ...] [--force]` | Create `stack.yml` & `.env.example`, then run `sync` |
| `keel-stack sync [--check]` | Validate `stack.yml` and deterministically render `generated/` (`--check` fails on drift) |
| `keel-stack up [--profile ...] [--no-detach]` | Verify zero drift and launch Docker Compose stack |
| `keel-stack down [--volumes]` | Stop stack (optionally removing volumes) |
| `keel-stack check [--live] [--strict]` | Validate schema, guardrails, rendered YAML/JSON, `docker compose config`, and optional live smoke checks |
| `keel-stack notify-test [--route ...] [--dry-run]` | Send a live test card through the reliable notifier |
| `keel-stack status [--json]` | Show active slots, retention, drift, endpoints, and Docker runtime status |
