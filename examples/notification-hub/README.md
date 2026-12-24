# Example: notification hub (design draft)

> **Draft example only.** The current keel-stack does not read the `hub`, `resources` or `projects` blocks yet. The design is in [`docs/notification-hub.md`](../../docs/notification-hub.md). It replaces the earlier capability-framework draft and the `examples/saas-starter/` example.

The example is one team (`acme`) with three projects that share one Supabase database. Its first worked case is **Supabase disk**, wired both ways:
- **pull:** Prometheus scrapes the Supabase Metrics API; rules fire P1 at ≥ 80 % and P0 at ≥ 95 %;
- **push:** Supabase notification emails go through Cloudflare Email Routing and a Worker to the ingest layer, which turns them into Alertmanager alerts.

| Path | What it is |
|---|---|
| [`stack.yml`](stack.yml) | Team-level config: `hub` (tiers, routes, channels), shared `resources`, `projects` |
| [`providers/supabase.yml`](providers/supabase.yml) | Provider module: how to scrape Supabase, default disk rule, which email mapping to use |
| [`mappings/`](mappings/) | Ingest mapping files (Supabase email, Sentry webhook, Stripe webhook) |
| `rendered/` | What `keel-stack sync` would generate. It is named `rendered/` rather than `generated/` so it can be committed |
| [`rendered/prometheus/prometheus.yml`](rendered/prometheus/prometheus.yml) | Scrape config: Supabase, json_exporter, blackbox, relay heartbeats |
| [`rendered/prometheus/rules/hub.rules.yml`](rendered/prometheus/rules/hub.rules.yml) | Alert rules (P0/P1/P2), plus [`hub.rules.test.yml`](rendered/prometheus/rules/hub.rules.test.yml) unit tests |
| [`rendered/alertmanager/alertmanager.yml`](rendered/alertmanager/alertmanager.yml) | Routing by severity, inhibition, receivers pointing at alert-relay |
| [`rendered/blackbox/blackbox.yml`](rendered/blackbox/blackbox.yml), [`rendered/json_exporter/config.yml`](rendered/json_exporter/config.yml) | Exporter configs |
| [`rendered/relay/config.json`](rendered/relay/config.json) | alert-relay config for the new routes, channels and ingest settings |
| [`rendered/docker-compose.yml`](rendered/docker-compose.yml) | Self-hosted deployment (Dokploy or any Docker host) |
| [`rendered/alloy/config.alloy`](rendered/alloy/config.alloy) | Grafana Cloud deployment: Alloy scrapes, Grafana Cloud hosts Prometheus and Alertmanager |

Items marked **需核实** ("to be verified") must be checked against the real provider before implementation. Examples are the Supabase disk `mountpoint` label, the Upstash field paths, and the wording of Supabase emails.

## Validation

`tests/upstream_validate.py` (run by `bash tests/run.sh`, required in CI) checks these files with the pinned upstream tools:

```bash
promtool check config --syntax-only rendered/prometheus/prometheus.yml
promtool check rules rendered/prometheus/rules/hub.rules.yml
(cd rendered/prometheus/rules && promtool test rules hub.rules.test.yml)
amtool check-config rendered/alertmanager/alertmanager.yml
blackbox_exporter --config.check --config.file=rendered/blackbox/blackbox.yml
```
