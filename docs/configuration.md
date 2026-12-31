# Configuration and CLI reference

keel-stack reads one `stack.yml`:

- **Notification hub** (`notify`, `hub`, `resources`, `projects`): which webhooks each level (P0 / P1 / P2) goes to, hub settings, shared resources and projects. `keel-stack build` turns it into native configs for your already-deployed Prometheus, Alertmanager, exporters and alert-relay. Field reference: [notification-hub-quickstart.md §7](notification-hub-quickstart.md#7-stackyml-字段参考). Connecting the components: [notification-hub-run.md](notification-hub-run.md).

The machine-readable schema is [`.keel-stack/schema.json`](../.keel-stack/schema.json). Credentials are only `${VAR}` references. The values live in `.env` (from `.env.example`) for whatever runs the components; keel-stack never reads them.

## Top-level keys

| Key | Purpose |
|---|---|
| `version` | Always `1` |
| `name` | Team / stack name |
| `notify` | `P0`, `P1`, `P2`: each a list of webhooks. An entry is `"${VAR}"` (the relay detects Feishu, Slack, Discord or Telegram from the URL; anything else is a generic JSON webhook) or `{ url: "${VAR}", channel: <name>, at: [ids], <setting>: "${VAR}" }`, e.g. `sign_secret` for Feishu, or `{ channel: pagerduty, routing_key: "${VAR}" }`. P2 arrives as one digest a day |
| `hub` | Target, public URL, `timezone` (times on cards and the digest), `digest: { mode, at }`, `repeat: { P0, P1, P2 }`, email ingest, mappings, endpoints, secrets directory |
| `resources`, `projects` | Shared services (provider modules) and the team's projects |
| `probes` | Configurable probes: `type: http \| tcp \| dns \| tls \| script` or `use: <plugin>`, each with `every`, `for`, `timeout`, `level`, `project` and type-specific fields ([probes.md](probes.md)). blackbox_exporter runs http / tcp / dns / tls; keel-prober runs scripts and plugins |

Rejected with a pointer to the migration notes:
- v0.7.0: the self-hosted stack (`presets`, `network`, `ingress`, `otel`, `grafana`, `metrics`, `traces`, `logs`, `errors`, `collectors`, `extensions`); v0.8.0: `hub.admin`. (`probes` was reused in v0.11.0 for configurable probes.)
- v0.10.0: `health_sources`, `services`, `providers`, `credentials`, a pre-hub `notify` (provider / routes / retries), and `hub.routes` / `hub.tiers` / `hub.mentions`. For the last three, `validate` prints the equivalent `notify:` block of your configuration.

## Commands

| Command | What it does |
|---|---|
| `keel-stack init [--example minimal\|team] [--dir D] [--force]` | Writes a commented starter `stack.yml` and a matching `.env.example`. Existing files are kept unless `--force`. `team` also writes `mappings/` |
| `keel-stack validate [--config F] [--json] [--strict]` | Offline format check: the schema and removed keys; `notify` lists webhooks for every level and named channels carry their settings; registered providers; `used_by` projects that exist; thresholds keyed `P0` / `P1` / `P2`; mapping files and their `examples`; credentials only as `${VAR}`; `.env.example` lists every referenced variable, including both relay tokens and every signature secret a mapping's `verify` uses (alert-relay rejects that mapping's events while the secret is empty; validate cannot see values). Exits 1 on errors (`--strict`: also on warnings) |
| `keel-stack build [--config F] [--out D] [--check]` | Runs `validate`, then writes `generated/hub/` (+ `RUNNING.md`). `--check` fails when the output is out of date |

Removed commands print a one-line hint and exit 2:

| Removed | Do instead |
|---|---|
| `check` | `keel-stack validate` |
| `doctor`, `status` | The "Is everything connected?" and wiring checklist sections of `generated/hub/RUNNING.md` |
| `verify`, `notify-test` | `curl POST <alertmanager>/api/v2/alerts`, one alert per severity (RUNNING.md) |
| `silence` | `amtool silence add\|query\|expire` or the Alertmanager UI |
| `digest` | `curl -XPOST -H "Authorization: Bearer …" <relay>/digest/flush` (`GET /digest` to look) |
| `deploy` | `mimirtool rules load` / `mimirtool alertmanager load` (RUNNING.md for the grafana-cloud target) |
| `plan`, `apply`, `setup` | The per-resource wiring checklist in RUNNING.md, done in the provider UIs |
| `build --reload` | `curl -XPOST <prometheus>/-/reload`, `<alertmanager>/-/reload`, `<relay>/-/reload` |
| `sync`, `up`, `down` | Removed in v0.7.0: run your components yourself |

## alert-relay tokens

| Variable | Who sends it | Endpoints |
|---|---|---|
| `ALERT_RELAY_INGEST_TOKEN` | Alertmanager (`secrets_dir/relay_ingest_token`), the Cloudflare Email Worker, scheduled jobs | `/webhook/alertmanager`, `/webhook/grafana`, `/webhook/watchdog`, `/heartbeat/<name>`, `/ingest/*` for mappings without `verify` |
| `ALERT_RELAY_ADMIN_TOKEN` | Operators, Prometheus (`secrets_dir/relay_admin_token`) | `/metrics`, `/digest`, `/digest/flush`, `/-/reload`, `/demo/metrics/*` |

Both go in `Authorization: Bearer <token>`. The relay refuses to start unless both are set and different. Mappings with `verify` (GitHub, Stripe, Sentry) are authenticated by their signature only, so their webhook URLs carry no token. `?token=` is accepted only on `/ingest/<name>` for a mapping that sets `accept_query_token: true` (a sender that can neither set a header nor sign); the token then ends up in the sender's logs, and `validate` warns about it.
