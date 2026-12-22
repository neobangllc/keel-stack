# keel-stack

**Pluggable, cloud-agnostic Docker runtime health and full-stack observability framework — drop onto any SaaS service in 15 minutes.**

[English](README.md) | [简体中文](README.zh-CN.md)

`keel-stack` is the runtime companion to [`keel`](https://github.com/brizenchi/keel) (GitHub code quality, CI gates, and release governance). Together, they govern **code → CI/CD → Docker runtime health & observability** on any Linux host using pure Docker Compose — zero AWS/Aliyun/GCP lock-in, yet seamlessly pluggable into managed cloud backends when you scale.

---

## Single Declarative Config (`stack.yml`)

```yaml
# yaml-language-server: $schema=.keel-stack/schema.json
version: 1
name: my-saas-obs

presets:
  - full-oss        # full local OSS stack: OTel + VictoriaMetrics + vmalert + Loki + Tempo + GlitchTip + Grafana + Blackbox + Feishu Relay
  - saas-pg-redis   # + postgres_exporter, redis_exporter, cron/worker heartbeat alerts
  - secure-ingress  # + Caddy auto HTTPS + Bearer token auth for OTLP & PromQL

ingress:
  domain: obs.example.com

services:
  - name: billing-api
    health_url: https://billing.example.com/healthz
    ready_url: https://billing.example.com/readyz
    alert_route: p0_prod
    keel_alert_rules: ../billing-api/ops/keel-alert-rules.yml # keel Contract A
```

## 6 Core Commands

```bash
# 1. Install (Linux / macOS — Python 3 + PyYAML or uv, Docker Compose v2+)
./install.sh

# 2. Initialize stack.yml + .env.example and render generated/
keel-stack init --preset full-oss,saas-pg-redis,secure-ingress

# 3. Validate stack.yml & deterministically render generated/ (--check for CI drift gate)
keel-stack sync [--check]

# 4. Run static guardrails, docker compose config check, and optional live smoke test
keel-stack check [--strict] [--live]

# 5. Start / stop the Docker Compose stack (blocks if stack.yml has unsynced drift)
keel-stack up
keel-stack down

# 6. Verify alert delivery & inspect endpoints/runtime status
keel-stack notify-test --route p0_prod
keel-stack status [--json]
```

---

## Bus + 6 Pluggable Slots Architecture

Your SaaS application code **only ever needs `OTEL_EXPORTER_OTLP_ENDPOINT` + `SENTRY_DSN`**. Swap any storage or alerting backend in `stack.yml` without touching application code:

```
SaaS Apps ──OTLP──► [Caddy TLS+Auth] ──► OTel Collector (memory_limiter + Cardinality Guard + PII Scrub + Tail Sampling)
                                             ├── Metrics: VictoriaMetrics | Prometheus | AWS AMP | Grafana Cloud | Datadog | OTLP
                                             ├── Traces:  Tempo | Jaeger | Honeycomb | Grafana Cloud | Datadog | OTLP | none
                                             └── Logs:    Loki | ClickHouse | Aliyun SLS | Datadog | OTLP | none
                    Errors:  GlitchTip (Sentry SDK compatible) | Sentry SaaS | External | none
                    Probes:  Blackbox (HTTP/TLS/TCP) | Uptime Kuma | none
                    Notify:  alert-relay (Feishu HMAC+code==0+Retry+Fallback | Slack | PagerDuty | Webhook) + Dead-Man's-Switch
                    UI Bus:  Grafana (100% GitOps datasources, Tempo⇄Loki jump, Exemplars, 4 dashboards + deploy overlays)
```

## 5 Built-In Production Guardrails
1. **OTel Pipeline Hardening**: `memory_limiter` first in every pipeline; automatic high-cardinality attribute stripping (`tenant_id`, `user_id`, `request_id`, `trace_id`, `session_id`, `email`, `raw_url`) on Metrics only (preserved on Traces/Logs); PII redaction on Traces/Logs; intelligent Tail Sampling (100% errors/5xx & slow `>= 1000ms`, 10% normal).
2. **Hard Resource & Disk Caps**: Every generated service enforces `restart: unless-stopped`, `mem_limit`, `json-file` log rotation (`20m × 3`), real `healthcheck`, and explicit storage retention (`30d` metrics / `14d` logs + compactor / `7d` traces).
3. **100% GitOps Provisioning**: Zero manual Grafana clicking — rebuild a full host in 5 minutes from `stack.yml`.
4. **Anti-Fatigue Alerting**: Tiered `P0`/`P1`/`P2` routing, root-cause inhibition rules (a service container OOM/crashloop silences that service's HTTP alerts; a down probe silences its latency alert), and Feishu cards with clickable **5-minute Grafana / Loki / Tempo + Runbook** deep links.
5. **Security & Dead-Man's-Switch**: `127.0.0.1` binding by default, Caddy Bearer token auth, `keel-stack check` catches public unauthenticated exposure, plus bidirectional Dead-Man's-Switch (`/healthz` + optional outbound heartbeat).

## 15-Minute SaaS Onboarding
1. **Boot `keel-stack`**: `keel-stack init --preset full-oss && cp .env.example .env && keel-stack check && keel-stack up`
2. **Add 5 env lines to your app Compose**: copy [`starters/docker-compose.app-snippet.yml`](starters/docker-compose.app-snippet.yml)
3. **Drop in a thin language starter**: [`starters/go/`](starters/go/README.md) · [`starters/node-ts/`](starters/node-ts/README.md) · [`starters/python/`](starters/python/README.md)
4. **Handshake with `keel` (optional)**: wire Contracts A (`ops/keel-alert-rules.yml`), B (Grafana deploy annotations + GlitchTip releases), and C (`post-deploy-verify.yml` PromQL gate) — see [`docs/keel-integration.md`](docs/keel-integration.md).

## Documentation
- [Architecture & Guardrails](docs/architecture.md)
- [Configuration Reference (`stack.yml` & CLI)](docs/configuration.md)
- [6 Pluggable Slots & Cloud Migration](docs/providers.md)
- [15-Minute SaaS Onboarding](docs/saas-onboarding.md)
- [Integrating with `keel` (Contracts A / B / C)](docs/keel-integration.md)
- [Operations, Backup & Runbooks](docs/operations.md)
- [Service Health Contract (`health.yml`)](docs/health-contract.md)
- [Examples](examples/full-oss.stack.yml) · [Changelog](CHANGELOG.md) · [License](LICENSE)
