# Integrating with `keel` (Contracts A, B, and C)

`keel` (GitHub code reliability & release governance) and `keel-stack` (Docker runtime health & observability) are intentionally separate repositories that handshake through three vendor-agnostic contracts defined in `brizenchi/keel#1`.

## Contract A: Code → Stack (`ops/keel-alert-rules.yml`)

In your SaaS application repository's `keel.yml`:

```yaml
# keel.yml (inside your SaaS repo)
version: 1
presets:
  - go-backend
  - docker-service
  - observability
  - feishu-alerts
  - production-service

service:
  name: billing-api
  health_path: /healthz
  ready_path: /readyz
  slo:
    p95_ms: 500
    error_rate: 0.01
    window: 5m
    for: 5m
    alert_route: p0_prod
  observability:
    export_alert_rules: true
    grafana_annotations: true
    sentry_release: true
    verify_promql: 'sum(rate(http_server_requests_total{service="billing-api",status=~"5.."}[5m])) / clamp_min(sum(rate(http_server_requests_total{service="billing-api"}[5m])), 1)'
    verify_max_value: 0.05
```

1. Running `keel sync` exports `ops/keel-alert-rules.yml` containing `KeelServiceHighErrorRate` and `KeelServiceHighLatencyP95`.
2. In `keel-stack`'s `stack.yml`, point `services[].keel_alert_rules` to that file (or place exported files inside `extensions.extra_alert_rules_dirs`).
3. Running `keel-stack sync` validates the YAML and merges the groups directly into `generated/alerts/rules.yml`.
4. `keel-stack`'s OTel Collector automatically maps OTel `resource.attributes["service.name"]` to the `service` metric label so the exported PromQL queries match out of the box.

## Contract B: Release → Stack (Deployment Annotations & GlitchTip Releases)

When `keel`'s `release.yml` promotes a release, it pushes:
1. **Grafana Deployment Annotation** (`POST ${GRAFANA_URL}/api/annotations` with `tags: ["deploy", "<service>"]`).
   - `keel-stack`'s `01-saas-service-overview.json` dashboard pre-configures an annotation overlay matching `tags: ["deploy", "deployment", "release"]` (`matchAny: true`), rendering vertical release markers directly on your RPS/error/latency charts.
2. **GlitchTip / Sentry Release Registration** (`POST ${SENTRY_URL}/api/0/organizations/${SENTRY_ORG}/releases/`).

Configure these **GitHub Repository Secrets** in your SaaS repo:

| Secret | Value |
| --- | --- |
| `GRAFANA_URL` | Your Grafana base URL (e.g. `https://obs.example.com`) |
| `GRAFANA_API_TOKEN` | Grafana Service Account token with `annotations:write` permission |
| `SENTRY_URL` | Your GlitchTip or Sentry base URL (e.g. `https://errors.example.com`) |
| `SENTRY_ORG` | GlitchTip / Sentry organization slug |
| `SENTRY_PROJECT` | GlitchTip / Sentry project slug |
| `SENTRY_AUTH_TOKEN` | GlitchTip / Sentry API token (`project:releases`) |

## Contract C: Stack → Release (PromQL Post-Deploy Gate)

During deployment, `keel`'s `post-deploy-verify.yml` queries your `keel-stack` PromQL API and triggers an automatic rollback + P0 alert if the error rate or latency breaches `verify_max_value`.

With `secure-ingress` (`ingress.provider: caddy`) enabled in `keel-stack`, Caddy exposes `/promql/api/v1/query` (and `/api/v1/query`) protected by `Authorization: Bearer ${PROMQL_BEARER_TOKEN}`.

Configure these **GitHub Repository Variables & Secrets** in your SaaS repo:

| Kind | Name | Value |
| --- | --- | --- |
| Variable | `POST_DEPLOY_HEALTH_URL` | `https://billing.example.com/healthz` |
| Variable | `POST_DEPLOY_READY_URL` | `https://billing.example.com/readyz` |
| Variable | `PROMQL_URL` | `https://obs.example.com/promql` |
| Variable | `POST_DEPLOY_PROMQL_WAIT_SECONDS` | `30` |
| Secret | `PROMQL_TOKEN` | Same value as `PROMQL_BEARER_TOKEN` in `keel-stack/.env` |

## External Dead-Man's-Switch (`keel` `probes.yml` → `keel-stack`)

To ensure you get alerted even if the `keel-stack` host itself loses power or internet, add `keel-stack`'s `/healthz` endpoint to `keel.yml`:

```yaml
# Inside your SaaS repo's keel.yml
probes:
  endpoints:
    - name: keel-stack-deadman
      url: https://obs.example.com/healthz
      expect_status: [200]
      expect_body: '"status": "ok"'
      severity: P0
      route: p0_prod
```

`keel` runs `probes.yml` from GitHub Actions every 15 minutes and alerts Feishu/Slack immediately if `keel-stack` goes dark.
