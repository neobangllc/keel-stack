# Configuration and CLI reference

keel-stack reads one `stack.yml`. It has two independent parts:

- **Health engine** (`providers`, `services`, `health_sources`, `credentials`, `notify`): which hosted provider covers each capability per service. Used by `plan`, `apply`, `doctor --health` and `verify --health`. Fields are documented in [health-contract.md](health-contract.md).
- **Notification hub** (`hub`, `resources`, `projects`): generates the configuration for your already-deployed Prometheus, Alertmanager, exporters and alert-relay. Used by `build`, `doctor`, `verify`, `silence`, `digest` and `deploy` (Grafana Cloud upload). The field reference is in [notification-hub-quickstart.md §7](notification-hub-quickstart.md#7-stackyml-字段参考); connecting components is covered in [notification-hub-run.md](notification-hub-run.md).

The machine-readable schema is [`.keel-stack/schema.json`](../.keel-stack/schema.json). Credentials are only `${VAR}` references.

## Top-level keys

| Key | Purpose |
|---|---|
| `version` | Always `1` |
| `name` | Team / stack name |
| `providers` | Stack-wide provider per capability (`errors`, `uptime`, `heartbeat`, `deploy_markers`, `notify`) |
| `services` | Inline service declarations or `health_file` references |
| `health_sources` | Files, directories or globs of keel-generated `health.yml` |
| `credentials` | Rename the environment variable behind a credential (`${VAR}` only) |
| `notify` | Legacy direct notification routes (route name -> webhook variable) used by `notify-test`, the health engine and alert-relay's `/webhook/sentry` |
| `hub`, `resources`, `projects` | Notification hub |

Keys of the removed self-hosted stack (`presets`, `network`, `ingress`, `otel`, `grafana`, `metrics`, `traces`, `logs`, `errors`, `probes`, `collectors`, `extensions`) are rejected with a pointer to the v0.7.0 migration notes in the [CHANGELOG](../CHANGELOG.md).

## Commands

| Command | What it does |
|---|---|
| `keel-stack check [--strict]` | Validates `stack.yml`: the schema, the health declarations and the hub block. Writes nothing |
| `keel-stack build [--check] [--reload]` | Notification hub: writes native configs to `generated/hub/`. `--check` fails on drift. `--reload` calls `/-/reload` on Prometheus, Alertmanager and alert-relay (also enabled by `hub.admin.reload`) |
| `keel-stack doctor [--offline] [--json] [--fail-on missing]` | With `hub:` it checks the hub: every severity has an exit, components are reachable, rules are loaded, Alertmanager routes are merged, the relay config is current, and provider coverage. `--health` runs the L0-L3 service checkup instead |
| `keel-stack verify [--yes]` | With `hub:` it sends one drill alert per severity. `--health` runs the provider verification (test error / card / incident) instead |
| `keel-stack silence add\|list\|expire` | Alertmanager silences |
| `keel-stack digest show\|flush` | The relay's P2 digest buffer |
| `keel-stack deploy [--yes]` | `grafana-cloud` target only: uploads rules and the Alertmanager config. Never starts containers |
| `keel-stack plan` / `apply [--yes] [--prune]` | Hosted provider wiring (Sentry, Better Stack) |
| `keel-stack notify-test [--route p0_prod] [--dry-run]` | Sends a test card to a legacy `notify` route |
| `keel-stack setup sentry-feishu` | Deprecated alias of `plan` / `apply --provider sentry` |

`init`, `sync`, `up`, `down` and `status` were removed in v0.7.0. They print a migration hint and exit with code 2.
