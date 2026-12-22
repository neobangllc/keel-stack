# Architecture

`keel-stack` uses a **stable core bus + 6 pluggable slots** architecture so your SaaS application code never locks into a cloud vendor or a single telemetry backend.

## High-Level Topology

```
SaaS Services (Go / Node / Python / Any OTel SDK)
   │  OTEL_EXPORTER_OTLP_ENDPOINT + SENTRY_DSN
   ▼
[Optional Caddy Ingress] ─── Auto HTTPS + Bearer Token Auth (/otlp, /promql, /healthz)
   │
   ▼
┌────────────────────────────────────────────────────────────────────┐
│  OpenTelemetry Collector (Data Bus)                                │
│  1. memory_limiter (first in every pipeline)                       │
│  2. service.name -> service metric label (keel Contract A)         │
│  3. Cardinality Guard (Metrics only: strips tenant_id/user_id/...) │
│  4. PII Scrubbing (Traces & Logs: redacts secrets/tokens/cookies)  │
│  5. Tail Sampling (100% errors/5xx & slow >=1s, 10% normal)        │
└──────┬─────────────────────┬──────────────────────┬────────────────┘
       │ Metrics             │ Traces               │ Logs
       ▼                     ▼                      ▼
 [Slot 1: metrics]     [Slot 2: traces]       [Slot 3: logs]
 VictoriaMetrics       Tempo / Jaeger /       Loki / ClickHouse /
 Prometheus / AMP /    Honeycomb / Datadog /  Aliyun SLS / Datadog /
 Grafana Cloud / OTLP  Grafana Cloud / OTLP   OTLP External
       │                     │                      │
       └──────────────┬──────┴──────────────────────┘
                      ▼
       ┌────────────────────────────────────┐
       │  Grafana (100% GitOps Provisioned) │  ◄─── Contract B (keel release.yml annotations)
       │  • Tempo ⇄ Loki trace_id jump      │
       │  • Exemplars -> Tempo              │
       │  • 4 Prebuilt Dashboards           │
       └──────────────┬─────────────────────┘
                      │
 [Slot 5: probes]     │  [Slot 4: errors]
 Blackbox / Kuma ─────┼─ GlitchTip / Sentry SaaS
                      ▼
        vmalert / Prometheus -> Alertmanager (Inhibition & Grouping)
                                      │
                                      ▼
                       [Slot 6: notify — alert-relay]
                       • Tiered routing (P0/P1/P2 & domain routes)
                       • 5m Grafana / Loki / Tempo + Runbook deep links
                       • Feishu HMAC-SHA256 + strict code==0 + retry + fallback
                       • Bidirectional Dead-Man's-Switch (/healthz + heartbeat)
```

## Five Built-In Production Guardrails

1. **OTel Pipeline Hardening**:
   - `memory_limiter` is always the first processor in `metrics`, `traces`, and `logs`.
   - High-cardinality attributes (`tenant_id`, `user_id`, `request_id`, `trace_id`, `session_id`, `email`, `raw_url`) are automatically dropped in the Metrics pipeline while preserved intact in Traces and Logs.
   - Sensitive fields (`authorization`, `cookie`, `set-cookie`, `password`, `passwd`, `secret`, `api_key`, `apikey`, `token`, `access_token`, `refresh_token`, `credit_card`) are redacted in Traces and Logs before storage.
   - Tail sampling keeps 100% of errors/5xx and slow requests (`>= 1000ms` by default) and probabilistically samples normal traffic (`10%`).
2. **Hard Resource & Disk Limits**:
   - Every generated Docker Compose service enforces `restart: unless-stopped`, `mem_limit`, `json-file` log rotation (`20m` × 3 files), and a real `healthcheck`.
   - Every local storage backend writes explicit retention limits (default: Metrics `30d`, Logs `14d` with Loki compactor, Traces `7d`, GlitchTip `30d`).
3. **100% GitOps Provisioning**:
   - Datasources, dashboards, alert rules, Alertmanager inhibition, and Caddy routing are generated deterministically into `generated/` by `keel-stack sync`.
4. **Anti-Fatigue Alert Governance**:
   - Root-cause inhibition silences a service's HTTP 5xx/latency alerts while its container is OOMKilled or crash-looping, and a probe's latency alert while that probe is down. Host/server monitoring is intentionally out of scope.
   - Alerts route cleanly by tier (`P0` → `p0_prod`, `P1` → `p1_ops`, `P2` → grouped low-frequency).
5. **Security & Bidirectional Dead-Man's-Switch**:
   - Internal ports bind to `127.0.0.1` by default inside an isolated Docker network (`keel-stack-net`).
   - `ingress.provider: caddy` adds TLS + Bearer Token authentication for OTLP and PromQL.
   - `alert-relay` exposes `/healthz` for external probes (such as `keel`'s `probes.yml`) and optionally sends periodic outbound heartbeats (`DEADMAN_HEARTBEAT_URL`).

## Next Reading
- [Configuration Reference](configuration.md)
- [Switching Providers (6 Pluggable Slots)](providers.md)
- [Integrating with `keel` (keel.yml → health.yml; PromQL contracts A / B / C as the self-hosted option)](keel-integration.md)
