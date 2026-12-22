# Changelog

All notable changes to `keel-stack` are documented in this file.

## [0.3.0] - 2026-12-22

Onboarding now runs entirely from the command line and YAML. It works like Terraform, but without a state file:
- `stack.yml` says which provider covers each capability and where alerts go;
- each `health.yml` says what the service needs;
- `keel-stack plan` reads every provider's real state and lists what is missing, what it would create and what it would change;
- `keel-stack apply` carries out that plan.

Highlights:
- **plan / apply.** `plan` is read-only, and `--fail-on drift` makes it a CI gate. `apply` asks for confirmation (`--yes` in CI) and is idempotent. Only resources keel-stack created are changed (their names start with `keel-stack: `); hand-made ones are never touched, and deleting needs `--prune`.
- **Provider plugins.** Each provider is a plugin that reads its state, computes the difference and applies one change. This release ships `sentry`, `betterstack` and `feishu`.
- **Better Stack is set up automatically.** `apply` creates uptime monitors and heartbeats. **The Better Stack create / update / delete calls follow its API docs but have only been tested against a mock, not yet against a real Better Stack account.** Check `plan` before the first `apply`.
- **Levels by service kind.** `kind: api | worker | cron`: an api proves it is alive through uptime checks, a worker or cron job through heartbeats.
- **Alerts routed by tier.** Critical services go to `p0_prod`, the others to `p1_ops`; both can be overridden.
- **Hosted-only mode.** Without `presets`, `keel-stack sync` renders only alert-relay.
- **The relay token reaches alert-relay.** `ALERT_RELAY_WEBHOOK_TOKEN` is passed to alert-relay, and self-hosted Alertmanager and Grafana send it too.

Upgrading from 0.2.0:
- Standard and best-effort services now alert on `p1_ops` (see *Changed*).
- `presets: []` now means hosted-only mode.
- `setup sentry-feishu` still works, as an alias of plan / apply.

### Added
- **`keel-stack plan` / `keel-stack apply`.** Like Terraform, but without a state file.
  - `plan` reads each provider's real state and lists what is missing, what would be created and what would be changed. `--fail-on drift` turns it into a CI gate.
  - `apply` carries out the plan after confirmation (`--yes` in CI) and is idempotent.
  - Only resources keel-stack created are changed: Sentry rules and Better Stack monitors / heartbeats carry the `keel-stack: ` name prefix. Deleting them needs `--prune`.
  - Providers are plugins (`keel_stack/providers/`) that read state, compute the difference and apply one change. This release ships `sentry`, `betterstack` and `feishu`.
- **Better Stack is wired automatically** (not yet verified against a real account).
  - For every probe URL no monitor covers, `apply` creates a monitor named `keel-stack: <service> <probe>`. It is checked every 180 s (critical / standard) or 300 s (best-effort), or at `providers.uptime.check_frequency`.
  - For every declared heartbeat it creates `keel-stack: <name>`, with period + grace = `max_age`.
  - It unpauses and re-times the monitors / heartbeats it created, and deletes them with `--prune` once they are no longer declared. Hand-made monitors and heartbeats count as coverage and are never touched.
- **Credential references.** The optional `credentials:` block in `stack.yml` accepts only `${VAR}` references. Values come from the environment, or from `.env` next to `stack.yml`; doctor, verify, plan and apply all read `.env`.
- **`kind: api | worker | cron`** in the health contract. An api's L0 is uptime checks of its probes. A worker or cron job has no HTTP port, so its L0 is its heartbeats, and it must declare at least one.
- **Alert routes by tier.** By default, critical services alert on `p0_prod`, and standard and best-effort services on `p1_ops`. Override with `providers.notify.tier_routes` in `stack.yml`, or per service with `providers.notify.route` / `alert_route`.
- **Shared Sentry projects told apart by a tag.** Set `providers.errors.tag_key` (for example `server_name`); `tag_value` defaults to the service name. doctor checks for events with that tag, and `apply` creates one new-issue rule per service, filtered on it.
- **Hosted-only mode.** A `stack.yml` that declares `providers:` and no `presets` or self-hosted slots (or says `presets: []`) renders only alert-relay: its Compose service, config and build context, plus the health catalog.
- alert-relay names the service behind a Sentry alert from the project's tag (`tag_key`), or from the project when only one service uses it, and routes it by that service's tier.
- `keel-stack doctor` adds `level_if_verified`: the level reached if every unverified capability turns out connected. The text report shows it next to the current level.
- Docs: README (both languages) and the startup guide now walk through YAML → `plan` → `apply` → `verify`. `examples/startup.stack.yml` is in hosted-only mode and includes a worker. The roadmap (`docs/health-contract.md` §11) lists what is not done yet: `init` (generating the YAML from a repository) and deploying alert-relay automatically.

### Changed
- Services without an explicit route used to alert on `p0_prod`. Standard and best-effort services now use `p1_ops` (`ALERT_WEBHOOK_P1_OPS`, falling back to `ALERT_WEBHOOK_URL`). Set `providers.notify.route: p0_prod` in `stack.yml` to keep the old behaviour.
- `presets: []` now means hosted-only mode (it used to render the default stack without presets).
- `keel-stack setup sentry-feishu` is now an alias for `plan --provider sentry` (and, with `--apply`, for `apply --provider sentry --yes`). It prints a hint to switch to plan / apply.
- doctor's hints: the Sentry token hint lists `team:read` (needed to create projects) and mentions `providers.errors.organization` as an alternative to `SENTRY_ORG`. Columns stay aligned with Chinese text.

### Fixed
- `ALERT_RELAY_WEBHOOK_TOKEN` is passed to alert-relay in the generated Compose. Self-hosted Alertmanager (bearer token from a file written at container start) and Grafana (`?token=` expanded from its environment) send it too, so setting the token no longer breaks self-hosted alerts.
- `keel-stack verify` without `--yes` now prints the plan even when credentials are missing. Missing prerequisites are marked ⛔ ("set this before `--yes`") instead of failing, and the dry-run exits 0. With `--yes` they still fail. `uptime` is skipped for services without probes.

## [0.2.0] - 2026-12-22

keel-stack is now **the assembly manual and checkup sheet for service health**. Teams buy hosted services (Sentry, Better Stack, Feishu). keel-stack:
- declares which provider covers each capability (`health.yml`);
- checks what is connected (`keel-stack doctor`);
- wires what it can (`keel-stack setup sentry-feishu`);
- proves alerts arrive (`keel-stack verify`).

The self-hosted OpenTelemetry / VictoriaMetrics / Grafana stack stays as an optional free option.

Host/server monitoring is removed. `collectors.node_exporter` is deprecated, is ignored in this release, and will be removed in the next one; see *Migration* below. The new health contract and commands are marked **experimental**.

### Added
- **Service health contract (experimental).** A service declares its health in a per-repo `health.yml` (the primary source, to be generated by `keel`), or inline in `stack.yml` `services[]` for services that don't use keel.
  - Schema: `.keel-stack/health.schema.json`. Docs: `docs/health-contract.md`.
  - Fields: tier (`critical` / `standard` / `best-effort`), onboarding level (L0–L3), probes, OpenSLO-aligned `slo` (`timeWindow`, `budgetingMethod`, `objectives.*.target/op/value`), dependencies, heartbeats and context.
  - Tier defaults: availability 99.9% / 99.5% / 99%.
  - `keel-stack sync` renders the resolved contracts to `generated/health/catalog.json`.
  - Opt-in: only services that set `tier` or `health_file` are managed. Other services behave as before.

- **Capability providers in the health contract (experimental).** `providers:` records which service covers each health capability:
  - `uptime`: `betterstack`, `keel-stack`
  - `notify`: `feishu` (`slack` / `pagerduty` / `webhook` are declaration-only)
  - `errors`: `sentry`, `keel-stack`
  - `heartbeat`: `betterstack`, `keel-stack`
  - `deploy_markers`: `sentry`, `keel-stack`

  Providers can be set per service (in `health.yml` or inline) or as stack-wide defaults in `stack.yml`. Older declarations stay valid: providers are inferred from the self-hosted stack where possible. Onboarding levels are now capability based (L0 uptime + notify, L1 + errors, L2 + heartbeat, L3 + deploy markers). Credentials only come from environment variables.

- **`keel-stack doctor` (experimental): the health checkup.** For each managed service and capability it reports one status: connected / partial / missing / unverified (no credentials, declaration only) / n/a. It also reports the onboarding level reached against the target, and concrete next steps.
  - Where credentials are present, it verifies through provider APIs: Better Stack monitor and heartbeat coverage; the Sentry project, DSN, first event, webhook → alert-relay, new-issue alert rule and releases; and the Feishu webhook config.
  - Output is human-readable Chinese text or `--json`. `--fail-on` makes it usable as a CI gate. It is read-only and never prints credentials.

- **`keel-stack verify` (experimental): end-to-end proof that alerts arrive.** It is dry-run unless `--yes` is given.
  - Feishu: a test card through the shared notifier, with the receipt checked.
  - Sentry: a test error via the DSN, confirmed ingested through the API, then confirmed delivered to Feishu by alert-relay.
  - Better Stack: monitor state, plus a test incident that is opened and auto-resolved.
  - Steps that can't be confirmed automatically are marked as manual checks.
- alert-relay: `POST /webhook/sentry` (Sentry issue → Feishu card with a Sentry Issue button), `GET /verify/sentry/<event_id>`, and `?token=` as an alternative to the Bearer header. The access log redacts tokens.

- **`keel-stack setup sentry-feishu` (experimental): automatic wiring.** For each service with `errors: sentry` it:
  - finds or creates the Sentry project (in `providers.errors.team` / `SENTRY_TEAM`);
  - enables the WebHooks plugin pointing at `<relay_url>/webhook/sentry`, keeping any existing webhook URLs;
  - creates a new-issue alert rule.

  It is dry-run by default (prints the plan), changes Sentry only with `--apply`, and is idempotent. Credentials come from the environment only and the relay token is never printed.

- Docs: README positioning rewritten for the new direction (declare → doctor → setup → verify on hosted services; self-hosted stack optional). Added `docs/startup-quickstart.md`, a 10-minute startup guide in Chinese.

### Deprecated
- `collectors.node_exporter` is ignored now and **will be removed in the next release**. Delete it from `stack.yml`, or the schema will reject it after that release.

### Removed (behaviour change)
- **Host/server monitoring is out of scope.** keel-stack models service health only.
  - `node_exporter` is no longer rendered by any preset. The `collectors.node_exporter` key is deprecated and ignored.
  - The `KeelStackHostDown`, `KeelStackHostDiskWarning` and `KeelStackHostDiskCritical` alerts are gone, along with the `KeelStackHostDown` inhibition rule.
  - Dashboard 02 is now `02 - Service Container Runtime`: the host CPU, memory and root-filesystem panels are removed, and the container panels are unchanged. Its uid `keel-container-health` is unchanged.
  - Presets are no longer described by machine size (`2C4G` / `4C8G`).

### Migration
- **No action needed** to keep a stack running. Existing `stack.yml` files still validate.
- **If you set `collectors.node_exporter: true`:** the key is ignored, and `keel-stack sync` / `check` print a deprecation warning. Delete the key to silence the warning.
- **After upgrading,** `keel-stack sync && keel-stack up` stops rendering the `node-exporter` service. Remove the leftover container with `docker compose -f generated/docker-compose.yml up -d --remove-orphans`.
- **If you still want host monitoring,** run it yourself, outside keel-stack's contract:
  - add a `node-exporter` service via `extensions.extra_compose_files`
  - scrape it via `extensions.extra_scrape_configs`
  - put host alert rules in `extensions.extra_alert_rules_dirs`
- **Silences, routes or dashboards** that referenced `KeelStackHost*` alert names or the host panels can be deleted.

## [0.1.0] - 2026-12-22

### Added
- Declarative single-file configuration (`stack.yml`) backed by Draft-07 JSON Schema (`.keel-stack/schema.json`) and `.env.example`.
- Zero-heavy-dependency CLI (`bin/keel-stack`, `install.sh`) with 7 core subcommands: `init`, `sync`, `up`, `down`, `check`, `notify-test`, and `status`.
- Five composable presets: `minimal` (2C4G), `full-oss` (4C8G), `cloud-hybrid`, `saas-pg-redis`, and `secure-ingress`.
- OpenTelemetry Collector + Grafana bus with 6 pluggable slots: `metrics`, `traces`, `logs`, `errors`, `probes`, and `notify`.
- Production stability & security guardrails: OTel `memory_limiter`, high-cardinality metric attribute stripping, PII scrubbing, tail sampling, mandatory Compose `mem_limit` / log rotation / `healthcheck`, storage retention enforcement, `127.0.0.1` default binding, and Caddy TLS + Bearer auth.
- Built-in `services/alert-relay/` with tiered routing, root-cause inhibition, Feishu HMAC-SHA256 signing, strict `code==0`/`StatusCode==0` receipt verification, exponential backoff retries, fallback webhook failover, 5-minute Grafana/Loki/Tempo deep links, and bidirectional Dead-Man's-Switch.
- Four GitOps-provisioned Grafana JSON dashboards with Tempo ⇄ Loki `trace_id` correlation, Exemplar linking, and `keel` Contract B deployment annotation overlays.
- Full alignment with `keel` Contracts A, B, and C.
- Drop-in SaaS starters for Go, Node.js/TypeScript, Python (FastAPI), and Docker Compose.
- Comprehensive automated test suite (`tests/run.sh`) covering schema validation, multi-provider rendering, real `docker compose config` verification, live HTTP mock alert-relay & `notify-test` testing, Contract A/B/C integration, security guardrails, starter syntax checks, and documentation link checking.
- Upstream config validation gate (`tests/upstream_validate.py`): every provider combo, example and the root `stack.yml` is rendered and checked with the real `promtool check rules/config`, `amtool check-config`, `blackbox_exporter --config.check` and `otelcol-contrib validate`, pinned to the same versions as the rendered images (`tests/install_upstream_tools.sh`, checksum-verified). Required in CI; a version mismatch between the validators and renderer image tags fails the gate.
- Optional `alert-relay` webhook shared secret (`ALERT_RELAY_WEBHOOK_TOKEN`, off by default): when set, `POST /webhook/*` requires `Authorization: Bearer <token>`.

### Changed
- `alert-relay` and `keel-stack notify-test` now share one notifier implementation (`keel_stack/notify.py`), so payloads, receipt checks, retries and fallback can no longer drift apart. `keel-stack sync` always renders a self-contained relay build context in `generated/alert-relay-src/`, with the notifier bundled as `keel_notify.py`.

### Fixed
- `cloud-hybrid` preset no longer leaks its `otlp-external` placeholder `external_endpoint` (`https://otlp.example.com/...`) into a slot the user switches to another provider (`honeycomb`, `aws-amp`, `aliyun-sls`, `grafana-cloud`) without an explicit endpoint; that provider's own default endpoint is used instead.
- `alert-relay` now verifies PagerDuty receipts (`status` must be `success`), as `notify-test` already did. Before, any 2xx counted as delivered.
- `alert-relay` returns `400` or `413` for a malformed `Content-Length`, a non-UTF-8 or invalid JSON body, or a body over `ALERT_RELAY_MAX_BODY_BYTES` (default 1 MiB). Before, the connection was dropped or the handler hung.
- `metrics.provider: aws-amp` without `metrics.external_endpoint` no longer silently ships the hardcoded `us-east-1` / `ws-example` remote_write URL. `sync` and `check` now print a warning with the exact URL to set; it is never an error, even with `--strict`. The rendered placeholder uses `aws_region` and an obvious `ws-REPLACE-ME` workspace.

[0.3.0]: https://github.com/brizenchi/keel-stack/releases/tag/v0.3.0
[0.2.0]: https://github.com/brizenchi/keel-stack/releases/tag/v0.2.0
[0.1.0]: https://github.com/brizenchi/keel-stack/releases/tag/v0.1.0
