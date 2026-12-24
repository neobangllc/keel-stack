# Configuration and CLI reference

keel-stack reads one `stack.yml`:

- **Notification hub** (`hub`, `resources`, `projects`): severities, routes and channels, shared resources and projects. `keel-stack build` turns it into native configs for your already-deployed Prometheus, Alertmanager, exporters and alert-relay. Field reference: [notification-hub-quickstart.md §7](notification-hub-quickstart.md#7-stackyml-字段参考). Connecting the components: [notification-hub-run.md](notification-hub-run.md).
- **Health declarations** (`services`, `health_sources`, `providers`, `notify`): the service health contract ([health-contract.md](health-contract.md)). `health_sources` also adds the services as hub projects.

The machine-readable schema is [`.keel-stack/schema.json`](../.keel-stack/schema.json). Credentials are only `${VAR}` references. The values live in `.env` (from `.env.example`) for whatever runs the components; keel-stack never reads them.

## Top-level keys

| Key | Purpose |
|---|---|
| `version` | Always `1` |
| `name` | Team / stack name |
| `hub`, `resources`, `projects` | Notification hub |
| `services`, `health_sources` | Health declarations (inline / `health_file` / keel-generated files) |
| `providers`, `notify` | Health contract defaults (declarative) |
| `credentials` | Accepted but unused since v0.8.0 (no command connects to providers); `validate` warns |

Keys of the removed self-hosted stack (`presets`, `network`, `ingress`, `otel`, `grafana`, `metrics`, `traces`, `logs`, `errors`, `probes`, `collectors`, `extensions`) are rejected with a pointer to the v0.7.0 migration notes. `hub.admin` was removed in v0.8.0.

## Commands

| Command | What it does |
|---|---|
| `keel-stack init [--example minimal\|team] [--dir D] [--force]` | Writes a commented starter `stack.yml` and a matching `.env.example`. Existing files are kept unless `--force`. `team` also writes `mappings/` |
| `keel-stack validate [--config F] [--json] [--strict]` | Offline format check: the schema and removed keys; health declarations; registered providers; `used_by` projects that exist; complete routes and channels; tier routes; thresholds keyed `P0` / `P1` / `P2`; mapping files and their `examples`; credentials only as `${VAR}`; `.env.example` lists every referenced variable. Exits 1 on errors (`--strict`: also on warnings) |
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
