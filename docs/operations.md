# Operations & Runbooks

## 5-Minute Full Rebuild on a Fresh Host

Because every datasource, dashboard, alert rule, and Caddy config is generated from `stack.yml`, migrating or rebuilding on a new Linux server takes under 5 minutes:

```bash
# 1. Clone your ops repo (containing stack.yml) and restore .env from your secret manager
git clone <your-ops-repo> && cd <your-ops-repo>
# Restore .env securely (never committed to Git)

# 2. Validate & render generated/
keel-stack sync
keel-stack check

# 3. Boot full stack
keel-stack up

# 4. Run live runtime smoke test + notification check
keel-stack check --live
keel-stack notify-test --route p0_prod
```

## Backup & Restore Strategy

Only stateful volumes need backup; all configurations live in Git (`stack.yml`):

| Volume | Priority | Backup Method |
| --- | --- | --- |
| `glitchtip_pg_data` | High (if using GlitchTip) | `docker compose -f generated/docker-compose.yml exec -T glitchtip-postgres pg_dump -U glitchtip glitchtip \| gzip > glitchtip.sql.gz` |
| `grafana_data` | Medium (annotations/users) | Stop Grafana briefly or copy `/var/lib/grafana/grafana.db` |
| `vm_data` / `prom_data` | Optional (short retention) | VictoriaMetrics supports hot snapshots via `POST /snapshot/create` |
| `loki_data` / `tempo_data` | Low (ephemeral 7d–14d) | Usually not backed up; rebuild fresh |

## Sizing & Scaling Guidelines

| Profile | Host Spec | Recommended Presets |
| --- | --- | --- |
| Small SaaS / MVP | 2 vCPU / 4 GB RAM / 40 GB SSD | `minimal` + `secure-ingress` |
| Production SaaS | 4 vCPU / 8 GB RAM / 100 GB SSD | `full-oss` + `saas-pg-redis` + `secure-ingress` |
| High-Volume / Multi-Region | 2 vCPU / 4 GB RAM local collector + managed cloud storage | `cloud-hybrid` + `secure-ingress` |

Adjust container limits directly in `stack.yml` (`otel.mem_limit`, `otel.memory_limiter_mib`, `metrics.mem_limit`, `logs.mem_limit`, `traces.mem_limit`) and run `keel-stack sync && keel-stack up`.

## Common Incident Runbooks

### 1. `KeelStackOtelDroppedData`
- **Cause**: Downstream storage (VictoriaMetrics/Loki/Tempo) is slow or unreachable, or `memory_limiter` is throttling spikes.
- **Check**: Open Dashboard `04 - keel-stack Self-Health` → inspect `OTel Collector Exporter Queue & Memory` and `docker compose -f generated/docker-compose.yml logs --tail=100 otel-collector`.
- **Fix**: Verify target storage health, increase `otel.mem_limit` + `otel.memory_limiter_mib`, or reduce `otel.tail_sampling.normal_sample_percentage`.

### 2. `KeelStackHostDiskWarning` (>80%) / `KeelStackHostDiskCritical` (>90%)
- **Cause**: High telemetry volume or Docker image build cache growth.
- **Check**: Run `df -h` and `docker system df`.
- **Fix**: Prune unused images (`docker image prune -af`), tighten `metrics.retention` / `logs.retention` / `traces.retention` in `stack.yml`, and run `keel-stack sync && keel-stack up`.

### 3. `KeelStackContainerOOMKilled` / `KeelStackContainerCrashLooping`
- **Cause**: A SaaS service or observability container exceeded its `mem_limit`.
- **Check**: Open Dashboard `02 - Docker Container & Host Health` → inspect memory working set vs limit, then check container logs in Loki.
- **Fix**: Diagnose memory leak via Tempo/Loki or raise `mem_limit` after confirming legitimate growth.

### 4. `KeelStackProbeTlsCertExpiringSoon`
- **Cause**: A monitored HTTPS endpoint's TLS certificate expires within `probes.tls_expiry_warn_days` (default `14` days).
- **Fix**: Check Caddy ACME renewal logs (`docker compose -f generated/docker-compose.yml logs caddy`) or renew the upstream certificate.
