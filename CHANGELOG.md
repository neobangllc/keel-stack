# Changelog

All notable changes to `keel-stack` are documented in this file.

## [0.11.0] - 2026-12-31

**Configurable, scriptable probes.** keel-stack covers detection and notification: service health, component health and LLM health. Probes are configured per probe in a top-level `probes:` (docs/probes.md). keel-stack still only generates configs; the components that run probes are yours to deploy.

```yaml
probes:
  api-login:
    type: http
    method: POST
    url: https://api.example.com/v1/auth/check
    headers: { Authorization: "Bearer ${PROBE_TOKEN}" }
    body: '{"ping":true}'
    expect: { status: [200], body_contains: '"ok":true', max_latency: 2s }
    every: 1m
    for: 3m
    level: P1
    project: nichepop
  db-port:  { type: tcp, target: "db.internal:5432", level: P0 }
  dns:      { type: dns, target: api.example.com, level: P1 }
  cert:     { type: tls, target: "api.example.com:443", expire_days: { P1: 14, P0: 3 } }
  claude:   { use: llm-anthropic, with: { model: claude-haiku-5-5, api_key: "${ANTHROPIC_API_KEY}" }, every: 5m }
  queue:    { type: script, run: ./checks/queue-depth.sh, env: { QUEUE_TOKEN: "${QUEUE_TOKEN}" }, every: 5m, timeout: 30s }
```

- **http / tcp / dns / tls run on blackbox_exporter**, with one generated module per probe: method, headers, body, status, body and latency assertions, redirects, DNS record and answer, TLS server name, certificate expiry bands. Secret headers (`Authorization: <scheme> ${VAR}` or a whole `${VAR}`) are read from secret files. blackbox_exporter is pinned to **v0.30.0** (was v0.25.0) for `http_headers` from files.
- **Scripts and plugins run on keel-prober**, a new image `ghcr.io/neobangllc/keel-stack-prober:<version>` (stdlib Python, published by the same release workflow).
  - Contract: exit code 0 = ok; an optional last stdout line `{"ok", "message", "latency_ms", "metrics"}`. The message is shown on the card, and `metrics` are exported as `keel_probe_metric`.
  - Each probe runs on its own schedule with a hard timeout (the process group is killed), at most 8 at a time.
  - A scrape never starts a check. A probe sees only the variables its config names.
  - The prober refuses to start without `KEEL_PROBER_TOKEN`; `/metrics` needs it.
- **Plugins:** a directory with `plugin.yml` (parameters, defaults, command). Built-in plugins: `llm-anthropic` and `llm-openai-compatible`. Each sends one tiny request and fails on a non-200 status, an empty reply, a timeout or `expect.max_latency`. A team adds its own plugins under `plugins/` next to stack.yml (`hub.plugins_dir`) without changing keel-stack. Secret parameters must be `${VAR}`.
- **Rules:**
  - `ProbeFailed` at the probe's `level` after `for` (default: one `every`, i.e. two failed checks in a row);
  - `ProbeSlow` (`expect.max_latency`);
  - `CertificateExpiring` (from `expire_days`);
  - `ProbeStale` (keel-prober stopped reporting a probe, or never did);
  - `ProbeRunnerDown` (blackbox / keel-prober cannot be scraped).

  Alertmanager groups by `probe` too and inhibits a probe's slow and certificate alerts while it fails. Cards show the probe's project or name, and the failure detail (HTTP status / body assertion / script message).
- `validate` checks every field of every type (required fields, durations, `timeout < every`, `every >= 10s`, levels, projects, assertion keys, header and body secrets, script paths inside the stack directory, plugin parameters).
- `build` writes the blackbox modules, `prober/config.json`, one scrape job per blackbox probe (interval = `every`), the `hub/prober` job (secret file `prober_token`) and the rules. RUNNING.md says what to mount where and which secret file goes to which container.
- `projects.<name>.probes: [URL]` keeps working as a 2xx shorthand.
- Also: `init` keeps the executable bit of template files (the team template has `checks/queue-depth.sh`). The top-level key `probes` (rejected since v0.7.0) has its new meaning.

Tests:
- `tests/test_probes.py`: 32 validation cases, build output per type, keel-prober contract / timeouts / env isolation / token / schedule, and both LLM plugins against mock endpoints (success, HTTP errors, empty reply, latency, redirect);
- promtool unit tests of the generated probe rules;
- the `hub-e2e` job runs keel-prober and blackbox against mock targets: an http assertion failure, a tcp failure, a script that fails and recovers, and the LLM plugin when its endpoint starts failing.

## [0.10.0] - 2026-12-31

**Breaking: notifications are configured per level only, the relay fails closed, and the health.yml contract is gone.** `keel-stack validate` rejects every removed key and says what to write instead; for the old routes it prints the converted block of your own configuration.

### Migration (do these in order)

1. **Notifications: `hub.routes` / `hub.tiers` / `hub.mentions` → top-level `notify`.** Each level lists its webhooks; the relay detects Feishu, Slack, Discord or Telegram from the URL (anything else is a generic JSON webhook):
   ```yaml
   notify:
     P0: [{ url: "${ALERT_WEBHOOK_P0}", at: [ou_xxx] }, { channel: pagerduty, routing_key: "${PAGERDUTY_ROUTING_KEY}" }]
     P1: ["${ALERT_WEBHOOK_P1}"]
     P2: ["${ALERT_WEBHOOK_P2}"]          # daily digest
   hub:
     digest: { mode: relay, at: "09:00" } # was tiers.P2.digest
     repeat: { P0: 30m }                  # was tiers.*.repeat
   ```
   - `at` replaces `hub.mentions` + `tiers.*.mention` (ids of that channel). `tiers.P0.escalate` becomes an entry under `notify.P0`, so only P0 alerts reach it. Before, an escalation was appended to a route by name, and a P1 sharing P0's route paged PagerDuty too.
   - Feishu signing: `{ url: "${VAR}", sign_secret: "${VAR}" }`. Telegram: one URL `https://api.telegram.org/bot<token>/sendMessage?chat_id=<id>`, or `{ channel: telegram, bot_token: "${VAR}", chat_id: "${VAR}" }`. A URL the relay cannot recognize (a proxy) needs `channel:`.
   - The variables of the examples and templates are renamed `ALERT_WEBHOOK_P0` / `_P1` / `_P2` (were `_P0_PROD` / `_P1_OPS` / `_P2_DIGEST`). Keep your own names if you like.
   - Relay metrics: `keel_alert_relay_deliveries_total{severity,status}` and `keel_alert_relay_channel_deliveries_total{severity,channel,status}` (the `route` label is gone).
2. **Tokens: `ALERT_RELAY_WEBHOOK_TOKEN` → two tokens.** The relay refuses to start unless both are set and different:
   - `ALERT_RELAY_INGEST_TOKEN`: Alertmanager, the Cloudflare Email Worker (`HUB_TOKEN`), heartbeats, mappings without `verify`;
   - `ALERT_RELAY_ADMIN_TOKEN`: `/metrics`, `/digest`, `/digest/flush`, `/-/reload`, `/demo/metrics`.
   - Secret files: `secrets_dir/relay_token` → `relay_ingest_token` (Alertmanager), plus a new `relay_admin_token` (Prometheus now scrapes the relay with it). Grafana Cloud placeholder: `__ALERT_RELAY_INGEST_TOKEN__`.
3. **Signed senders lose the token from their URL.** GitHub, Stripe and Sentry webhooks point at `<public_url>/ingest/<name>` without `?token=`. The relay accepts their events only with a valid signature, and **rejects them (HTTP 503) while the signing secret is empty**: set `GITHUB_WEBHOOK_SECRET`, `STRIPE_WEBHOOK_SECRET`, `SENTRY_CLIENT_SECRET`. `client_secret` (sentry) and `webhook_secret` (stripe) are now required credentials.
4. **Heartbeats** send `Authorization: Bearer $ALERT_RELAY_INGEST_TOKEN`; `?token=` is refused. Admin endpoints never take `?token=`. A team mapping for a sender that can neither set a header nor sign can opt in with `accept_query_token: true` (validate warns).
5. **Remove `health_sources`, `services`, `providers`, `credentials` and a pre-hub `notify`** from stack.yml. keel v3 no longer generates `health.yml`; declare each service under `projects:` (tier, probes, heartbeats, aliases, repos).
6. **Relay image:** `ghcr.io/neobangllc/keel-stack-relay:0.10.0` (public; no `docker login`).

### Security and reliability fixes
- **Dead-man's switch:** the relay used to POST to `DEADMAN_HEARTBEAT_URL` every 5 minutes from a background thread, so the external switch stayed green even when Prometheus or Alertmanager was down. The thread is gone: the switch is pinged only when the Watchdog alert arrives at `/webhook/watchdog` (Prometheus → Alertmanager → relay), at most once a minute.
- **Fail closed:** no token → the relay does not start; an unset token rejects what it guards; a mapping with `verify` and an empty secret rejects its events and the startup log names the variable; unauthenticated requests to `/ingest/<name>` that match nothing get 401, not 202.
- **Card injection:** external text (labels, annotations) is marked by the relay and escaped by each channel's `escape()`: Feishu `<at …>` / Markdown, Slack `<!channel>` / `<!here>` / `<url|text>`, Discord `@everyone` / `@here` / Markdown, Telegram HTML. Buttons and links accept https URLs only. P2 digest cards never mention anyone.
- **Outbound HTTP never follows redirects** (channels, Alertmanager, dead-man switch): a 3xx is a failed delivery.
- **Atomic reload:** `/-/reload` builds the new config and swaps one reference (it used to clear the live dict, so a concurrent request could see an empty config). The digest and IMAP workers restart to match the new config.
- **Time zone:** times on cards (P2 digest) use `hub.timezone`, no longer UTC.
- **Image:** base image pinned by digest, Actions pinned by full commit SHA, Dependabot keeps both current.

### Removed
- `health_sources`, the `health.yml` contract (`docs/health-contract.md`, `.keel-stack/health.schema.json`, `keel_stack/health/`), `examples/keel-e2e/`, `examples/startup.stack.yml`, `examples/service-health.stack.yml`, `hub.discover_projects`.
- Relay: `/webhook/sentry`, `/verify/sentry`, the legacy string routes and `DEFAULT_ROUTES`, `service_routes`, `service_runbooks`, Grafana / Loki / Tempo deep links, `notify` channel alias `alertmanager`, the `labels.route` override.

### Docs
- `docs/keel-integration.md` rewritten: keel only reviews code; failed CI on main reaches the team through the `github` provider. README no longer calls the repository private.

## [0.9.0] - 2026-12-24

**GitHub CI failure notifications move into the hub** (keel v3 drops its own CI notifications).

New event-source provider `github` (provider module `providers/github.yml` + mapping `mappings/github.webhook.yml`; data only, no GitHub-specific code):
- **`/ingest/github`** receives `workflow_run` webhooks and verifies `X-Hub-Signature-256` with the resource's `webhook_secret` (`${VAR}`, required). A bad signature gets 401.
- Failed or timed-out runs on the repository's **default branch** → P1, or P0 when the project is `tier: critical`. The next success of the same workflow on that branch resolves the alert (`CIWorkflowFailed`, labels `project`, `repo`, `workflow`, `branch`). An alert nobody fixes ends after 72h.
- Runs triggered by pull requests (`pull_request`, `pull_request_target`) and runs on other branches never notify. `ping` and in-progress events are ignored (202).
- Repositories map to projects through the new **`projects.<name>.repos: [owner/repo]`** (a repo can belong to one project only; aliases work too). An unknown repository arrives as **P2** and its card says `未登记仓库 owner/repo`.
- Failed release workflows are `workflow_run` events too. Failed GitHub *deployments* are optional: the team mapping `examples/notification-hub/mappings/github-deployments.webhook.yml` (`deployment_status`, `/ingest/github-deployments`) turns on once it is listed in `hub.mappings`.

stack.yml:
```yaml
resources:
  github-acme:
    provider: github
    credentials: { webhook_secret: "${GITHUB_WEBHOOK_SECRET}" }
    used_by: [nichepop]
projects:
  nichepop: { tier: critical, repos: [acme/nichepop-backend] }
```
- `validate` rejects a github resource without `webhook_secret` and a plaintext secret. It also rejects a repo listed under two projects, and checks that `.env.example` lists `GITHUB_WEBHOOK_SECRET`.
- `build` puts the mapping and the repo → project / tier tables into `relay/config.json`. RUNNING.md's wiring checklist gives the GitHub steps: Settings → Webhooks, Payload URL, `application/json`, the secret, and only "Workflow runs".
- `init` templates: `minimal` and `team` include a github resource and `repos`. The quickstart has a new section, §3.5 "GitHub：主分支 CI 失败通知"; later sections are renumbered. The demo sends signed GitHub events with curl.

Generic mapping features (usable by any event source, docs/notification-hub.md §18.2):
- `verify.hmac_sha256.prefix` (e.g. `sha256=`).
- `match.jsonpath_not` (exclude values) and `match.same` (two fields equal and non-empty).
- Values: `lookup` may be a list (chained tables, e.g. `[projects.by_alias, projects.tier]`), `lookup_miss` (template when the first table misses), `map_default`. Lookup now runs before `map`.
- `alert.severity` may be a value spec; it must yield P0/P1/P2.
- Relay lookups gain `projects.tier`.
- Provider module credentials can be `required: true`.

Tests: engine unit tests (prefix signatures, `same`, `jsonpath_not`, chained lookups), mapping conformance examples, a live relay `/ingest/github` test (good/bad/missing signature, failure → P1, success → resolved, PR run and ping ignored). The Docker e2e (`hub-e2e`) now posts a signed workflow_run failure, waits for the `CIWorkflowFailed` card, and checks that a success sends `[RESOLVED]`.

Relay image: `ghcr.io/brizenchi/keel-stack-relay:0.9.0`.

## [0.8.0] - 2026-12-24

**Breaking: the CLI only does format checks and configuration scaffolding.**
- One `stack.yml` decides severities and notifications. One `.env` holds the connection keys. Everything else is done by people.
- The CLI never connects to anything: not providers, not Prometheus / Alertmanager / alert-relay.

Commands (only these three):
- **`keel-stack init [--example minimal|team] [--dir D] [--force]`** writes a commented starter `stack.yml` and a matching `.env.example` (`team` also writes `mappings/`). Existing files are kept unless `--force`. In v0.7.0 `init` only printed a migration hint; it is now the scaffold.
- **`keel-stack validate [--json] [--strict]`** is an offline format check. It covers:
  - the schema and removed keys;
  - health declarations and `health_sources`;
  - provider modules registered;
  - `used_by` pointing at declared projects (now an error);
  - routes complete for their channel, and tier routes defined;
  - thresholds keyed P0/P1/P2;
  - mapping files, which must pass their own `examples`;
  - credentials only as `${VAR}` (plaintext is rejected with a clear message);
  - `.env.example` next to `stack.yml` listing every referenced variable.

  It exits 1 on errors (`--strict`: also on warnings). It replaces `check`.
- **`keel-stack build [--check]`** runs `validate` first, then writes `generated/hub/` as before. `RUNNING.md` now also contains the manual equivalents:
  - reload (`curl -XPOST …/-/reload` for Prometheus, Alertmanager and the relay);
  - one test alert per severity (`curl POST <alertmanager>/api/v2/alerts`);
  - silences (`amtool`);
  - sending the P2 digest now (`curl POST <relay>/digest/flush`);
  - the Grafana Cloud upload (`mimirtool` / `cortextool`, with the token placeholder);
  - a wiring checklist per resource and project, from a new `checklist` field in the provider modules;
  - an "is everything connected?" list.

Removed (each prints one line pointing at the manual equivalent and exits 2):
- `doctor` (hub report and the `--health` L0–L3 checkup), `verify` (hub drill and provider verification), `silence`, `digest`, `deploy` (including the Grafana Cloud upload), `plan`, `apply`, `setup`, `notify-test`, `check` (renamed `validate`).
- `sync`, `up`, `down` and `status` (removed in v0.7.0) print the same kind of hint.
- `build --reload` and `hub.admin`.
- **Code:**
  - the provider plugins and clients (`keel_stack/providers/`, `keel_stack/vendors/`, `plan.py`, `doctor.py`, `verify.py`);
  - the hub's doctor / verify / silence / digest / deploy / reload code and consistency checks;
  - the deploy-target methods `deploy` and `api` (the interface gains `manual_steps`);
  - the runtime helpers of `credentials.py` (only `${VAR}` parsing remains).
- **Docs and tests:**
  - `docs/startup-quickstart.md` (its flow was `plan` / `apply` / `doctor` / `verify`);
  - `tests/test_doctor.py`, `test_verify.py`, `test_plan.py`, `test_plan_betterstack.py`, `test_keel_e2e.py`, `tests/mock_vendors.py`.

Kept:
- **alert-relay at runtime:** ingest, channels, the digest buffer and its HTTP endpoints, `/-/reload`.
- **The registries and conformance tests:** provider modules, event mappings, channels, deploy targets.
- The health contract (`health.yml` schema v1).

Changed:
- `examples/keel-e2e` is now a notification-hub stack. Its services come in as projects through `health_sources`, and a discovered service's `providers.errors.project` becomes a Sentry alias when no other service shares it.
- Every example ships a `.env.example`.
- Docs fixed:
  - the stale Compose / `deploy --yes` header of `examples/notification-hub/stack.yml`;
  - the `/webhook/sentry` note: it still works, routes by Sentry level only since v0.7.0, and `/ingest/sentry` is recommended;
  - the leftover "listens on 127.0.0.1" note.
- The CI job `hub-e2e` follows RUNNING.md with curl (reload, test alerts per severity, digest flush) against test-only components.

Migrating from 0.7.0:
1. Replace `keel-stack check` with `keel-stack validate`.
2. Create `.env.example` next to `stack.yml`. Either `keel-stack init --dir <tmp>` and copy it, or list every `${VAR}` yourself; `validate` names the missing ones.
3. Remove `hub.admin` from `stack.yml`, and declare every project named in `used_by`.
4. Replace `build --reload`, `doctor`, `verify`, `silence`, `digest` and `deploy` in scripts and CI with the commands in `generated/hub/RUNNING.md`.
5. Do the provider wiring that `plan` / `apply` used to do (Sentry project, webhook and alert rule; Better Stack monitors and heartbeats) in the provider UIs, following the wiring checklist.

## [0.7.0] - 2026-12-24

**Breaking: keel-stack only connects services you already run.** It contains no Docker Compose and no deployment of any kind. You deploy Prometheus (or VictoriaMetrics / Mimir), Alertmanager, the exporters and alert-relay however you like, or you use Grafana Cloud. keel-stack generates their configuration, checks that they use it, and keeps wiring hosted providers (`plan` / `apply`).

Removed:
- **Commands:** `keel-stack init`, `sync`, `up`, `down` and `status`. They now print a migration hint and exit with code 2.
- **The self-hosted observability stack they rendered:**
  - presets (`minimal`, `full-oss`, `cloud-hybrid`, `saas-pg-redis`, `secure-ingress`);
  - the OpenTelemetry Collector, VictoriaMetrics / vmalert, Prometheus, Loki, Tempo, Jaeger, ClickHouse, GlitchTip, Uptime Kuma, cAdvisor, the postgres / redis exporters and the Caddy ingress;
  - the Grafana provisioning and the four bundled dashboards (`keel_stack/renderers/`, `keel_stack/dashboards/`).
- **stack.yml keys** `presets`, `network`, `ingress`, `otel`, `grafana`, `metrics`, `traces`, `logs`, `errors`, `probes`, `collectors` and `extensions`. They are now rejected with a pointer to these notes.
- **The language starters** (`starters/go`, `node-ts`, `python`, and the Compose app snippet) and the old self-hosted examples (`examples/{minimal,full-oss,cloud-hybrid,saas-pg-redis}.stack.yml`, `examples/keel-alert-rules.sample.yml`, the root `stack.yml` and `.env.example`).
- **Docs:** `docs/architecture.md`, `docs/providers.md`, `docs/operations.md`, `docs/saas-onboarding.md`, and the reference `docs/run/docker-compose.yml` added in 0.6.0.
- **Health engine:**
  - `doctor` no longer infers the `keel-stack` provider from the self-hosted stack;
  - an explicit `keel-stack` provider now means "covered by the notification hub" and is reported as `unverified`, pointing at the hub report;
  - `services[].keel_alert_rules` is ignored, with a warning.
- The legacy `services/alert-relay/Dockerfile` build context is gone. `services/alert-relay/Dockerfile` is now the published image's Dockerfile (formerly `Dockerfile.release`).

Changed / added:
- **`keel-stack check`** now only validates `stack.yml`: the schema, the health declarations and the hub block. It writes nothing.
- **New docs:** `docs/notification-hub-run.md` is rewritten as "connecting already-deployed components". It covers:
  - which generated file each component mounts or merges, and which secrets and environment variables it needs;
  - how to reload each component;
  - the doctor checks;
  - connection notes for Dokploy, Kubernetes and an existing Prometheus.
- **The quickstart demo** assumes components are already deployed (with official image references), or uses the Grafana Cloud free tier.
- **`keel-stack build --reload`** (or `hub.admin.reload: true`) calls `/-/reload` on Prometheus, Alertmanager and alert-relay. It is opt-in.
- **`hub.admin`** sets `prometheus_url`, `alertmanager_url` and `relay_url`: where keel-stack reaches the running components for `doctor`, `verify`, `silence` and reload.
- **`keel-stack doctor`** (hub) now checks, besides reachability and exits:
  - the hub rules are loaded in Prometheus and match `generated/hub`;
  - the `hub/*` scrape jobs are configured;
  - Alertmanager has the hub receivers, sub-routes and inhibit rules (this works for configs merged into an existing Alertmanager);
  - the relay runs the current `relay/config.json`.
- **alert-relay:** `POST /-/reload` re-reads the config file and keeps state. `/healthz` reports `config_sha256`.
- `tests/upstream_validate.py` validates only the hub output. otelcol-contrib is no longer installed.
- **CI:**
  - the `hub-e2e` job runs against components stood up by a test-only `tests/e2e/docker-compose.yml`;
  - it also exercises `build --reload` and `doctor --fail-on missing`;
  - the relay image is smoke-tested from `services/alert-relay/Dockerfile`.
- **Relay image:** `ghcr.io/brizenchi/keel-stack-relay:0.7.0` (amd64 and arm64, private like the repository).

Migrating from 0.6.0 or earlier:
1. **If you used `sync` / `up` (self-hosted stack):** keel-stack no longer manages it.
   - To keep what is running, stop managing it with keel-stack. The last rendered `generated/` files keep working on their own.
   - Otherwise deploy your own Prometheus / Alertmanager / exporters and describe your services in the notification hub (`hub:` / `resources:` / `projects:`). See `docs/notification-hub-quickstart.md`.
   - Remove the removed keys from `stack.yml`. `keel-stack check` lists them.
2. **If you used the 0.6.0 reference Compose:**
   - Keep running it as your own deployment file; it is no longer maintained here.
   - Add `hub.admin` URLs if keel-stack does not run on the same host.
   - Use `keel-stack build --reload` to apply changes.
3. **If you used only hosted providers (Sentry / Better Stack / Feishu):**
   - Nothing changes for `plan` / `apply` / `doctor --health` / `verify --health`.
   - Run alert-relay from the published image instead of `keel-stack up` (`docs/startup-quickstart.md` §4).
   - The legacy `/webhook/sentry` path routes by Sentry level, because per-service tier routing came from the removed `sync` config. Use the hub's `/ingest/sentry` for tiers, grouping and silences.
4. **If you set `providers.*: keel-stack`:** it stays valid, but `doctor --health` now reports it as covered by the notification hub (`unverified`) and you check it with the hub `doctor`.

## [0.6.0] - 2026-12-24

**Breaking: keel-stack no longer runs the notification hub's containers.** `keel-stack build` now generates only the native config of each component. You run the components yourself, and [`docs/notification-hub-run.md`](docs/notification-hub-run.md) gives reference setups for:
- Docker Compose (a copyable reference file, not generated);
- Dokploy;
- an existing Prometheus/Alertmanager (merge rules and routes only);
- Kubernetes.

Changes:
- `keel-stack build` writes `prometheus/` (with `rules/`), `alertmanager/`, `blackbox/`, `json_exporter/`, `relay/config.json`, `.env.example` and a new `RUNNING.md`. `RUNNING.md` lists the pinned images, mounts, addresses and secret files this build expects. **`docker-compose.yml` and `alert-relay-src/` are no longer generated.**
- **alert-relay is a published image:** `ghcr.io/brizenchi/keel-stack-relay:<version>`, for linux/amd64 and linux/arm64.
  - The release workflow builds and pushes it on every `v*` tag (`.github/workflows/release-image.yml`, `services/alert-relay/Dockerfile.release`).
  - The package has the repository's visibility (private), so pulling needs `docker login ghcr.io` with a token that has `read:packages`.
- **Deploy targets:**
  - `hub.target: compose` is renamed `self-hosted`. The old value still works, with a warning.
  - `keel-stack deploy` on a self-hosted hub no longer starts anything. It explains the change, points to the docs and exits 2.
  - On `grafana-cloud`, `deploy --yes` still uploads the rules and the Alertmanager config, but no longer starts Alloy, the exporters or the relay.
- **New `hub.endpoints`:** the `host:port` the generated configs use to reach Alertmanager, the relay, blackbox and json_exporter. The defaults match the reference Compose service names.
- **New `hub.secrets_dir`:** where Prometheus, json_exporter and Alertmanager read secret files. Default `/run/secrets`.
- Pinned run images live in `keel_stack/hub/images.py`. Tests keep them in lockstep with the reference Compose and the upstream validator versions.
- **CI:**
  - promtool / amtool / blackbox_exporter validation is unchanged;
  - a new `hub-e2e` job builds the relay image and runs the quickstart demo with the reference Compose and a mock channel: P1, P0, resolved, P2 digest and the verify drill.

Fixed:
- Severity inhibition (P0 hides P1/P2, P1 hides P2) now applies only between pulled metrics. Before, an open P1 Sentry issue suppressed every P2 Sentry issue of the same project, because both shared the same alertname and project. The new CI end-to-end job found this.

Migrating from 0.5.0:
1. Upgrade keel-stack and run `keel-stack build`. In `stack.yml`, replace `hub.target: compose` with `self-hosted` (optional; it still works with a warning).
2. Copy `docs/run/docker-compose.yml` (removed in 0.7.0) next to `stack.yml`.
   - If you used provider credentials, add the secrets listed in `generated/hub/RUNNING.md` to its `secrets:` block.
   - It reads the same `.env` as before.
3. `docker login ghcr.io`, then `docker compose --env-file .env up -d` (add `--profile json` for Upstash / Resend / json resources). The data volumes have new names, so silences and the P2 buffer start empty once.
4. Stop the old stack: `docker compose -f generated/hub/docker-compose.yml down`. Run it before `build`, or keep a copy of the old file, because `build` removes it.
5. Grafana Cloud users: keep running `keel-stack deploy --yes` for the upload, and run Alloy, the exporters and the relay as described in `docs/notification-hub-run.md` §5.

The legacy self-hosted observability stack (`keel-stack sync` / `up` with presets) is unchanged in this release.

## [0.5.0] - 2026-12-24

keel-stack is now a **small team's alert notification hub**, Feishu first. It follows the Prometheus ecosystem: numeric signals become exporter → Prometheus rules, and provider events go through a thin ingest layer into the Alertmanager API. Everything leaves through Alertmanager → alert-relay → Feishu / Slack / Telegram / Discord, with P0/P1/P2 severities. Start here: [`docs/notification-hub-quickstart.md`](docs/notification-hub-quickstart.md) (10-minute local demo, no provider account). Design, decisions and interfaces: [`docs/notification-hub.md`](docs/notification-hub.md).

Highlights:
- **`keel-stack build`** turns one team-level `stack.yml` into `generated/hub/`. The new blocks are `hub`, `resources` (shared resources declared once) and `projects`. The output contains:
  - Prometheus scrape config and rules: P0/P1/P2 bands per signal, probes, certificate expiry, heartbeats, watchdog;
  - Alertmanager routing and inhibition;
  - blackbox and json_exporter configs;
  - alert-relay config;
  - a Cloudflare Email Worker;
  - Docker Compose.

  No credential is ever written to a file: credentials reach containers as Compose secrets from the environment.
- **Provider modules are data files.** Pull providers:
  - Supabase: its own Metrics API, scraped directly;
  - Upstash and Resend: via json_exporter;
  - generic JSON API;
  - blackbox probes.

  Push providers: Sentry, Stripe, Supabase notification emails. Teams add their own with `hub.providers_dir` and `hub.mappings`, without code.
- **Ingest layer** in alert-relay:
  - `POST /ingest/<name>` and `POST /ingest/email` take JSON, or raw RFC 822 email;
  - an IMAP poller is also available;
  - signatures are checked with generic `hmac_sha256` / `timestamped_hmac_sha256`;
  - alerts are POSTed to Alertmanager `/api/v2/alerts`;
  - a pushed event and a pulled metric about the same thing share one `alertname`, so Alertmanager inhibits the duplicate.
- **Channels** behind one interface (`config_errors / target / render / receipt`) with a registry:
  - Feishu, Slack, Telegram, Discord and generic webhook;
  - PagerDuty and Better Stack as P0 escalation exits;
  - a route can fan out to several channels and @-mention on-call.
- **P2 daily digest.** The default mode buffers P2 in the relay, persisted across restarts, and sends one card at a fixed time and timezone; `keel-stack digest flush` sends it now. The alternative mode uses only Alertmanager's long group interval.
- **Deploy targets:**
  - `compose` (self-hosted, first-class);
  - `grafana-cloud`: Alloy plus relay run locally, and `keel-stack deploy --yes` uploads the rules and the Alertmanager config through the Mimir API, injecting the relay token in memory only.
- **Operations:**
  - `keel-stack deploy`, `silence add|list|expire`, `digest show|flush`;
  - with a `hub:` block, `doctor` reports which notifications are not wired and whether every severity has an exit, and `verify --yes` sends one drill alert per severity;
  - `--health` keeps the v0.4 checkup.
- **Conformance tests for each seam:** metric sources (promtool tests of every module's thresholds), event mappings, email sources (including the generated Worker under node), Alertmanager API, channels and deploy targets. A test also forbids provider/channel/target branches in core code.

Fixed:
- `keel-stack` installed by `install.sh` (a symlink in `~/.local/bin`) now finds its checkout. Before, it failed with "No module named keel_stack".

Deprecated:
- alert-relay `POST /webhook/sentry` (Sentry straight to the channel) logs a deprecation notice and will be removed in the next minor version. Point Sentry at `/ingest/sentry` instead.
- `plan` / `apply` are frozen: they stay as an optional wiring helper, and no new providers will be added.

Upgrading from 0.4.0:
- Nothing changes unless you add a `hub:` block.
- `sync`, `plan`, `apply`, `doctor` and `verify` behave as before without one.
- The alert-relay image now includes tzdata and a state directory (`/var/lib/alert-relay`).

## [0.4.0] - 2026-12-23

keel and keel-stack now work as one flow. `keel.yml` is the only file a service team edits:
- keel generates each service's `health.yml` from it;
- keel-stack plans, applies and verifies the providers from those files;
- keel registers a Sentry release on every deploy, and `doctor` sees it as L3;
- keel checks each deploy against the health endpoints and the number of new Sentry errors.

No self-hosted Prometheus is needed. The PromQL contracts still work, as the self-hosted option.

Highlights:
- **keel integration.** keel-stack recognises a `health.yml` generated by keel (its header comment and `generated_by` block). It reads such files without warnings, also when only the keel version differs. `doctor` and `plan` show `来源：keel 生成`.
- **health.yml schema 1.1, versioned.**
  - The schema has a stable `$id` (`https://github.com/brizenchi/keel-stack/schemas/health/v1.json`). To download it, use a tagged URL such as `https://raw.githubusercontent.com/brizenchi/keel-stack/v0.4.0/.keel-stack/health.schema.json`.
  - A written compatibility policy says which changes are minor and which are breaking. After a new major version ships, the old one stays supported for at least one more minor release.
- **`health_sources`: many service repos at once.** One `stack.yml` entry such as `../services/*/ops/health.yml` picks up every service. Missing files, wrong format versions, invalid files and duplicate names are listed in `plan`; those files are skipped, and `plan --fail-on drift` fails until they are fixed.
- **Integration guide and end-to-end example.** `docs/keel-integration.md` is rewritten around hosted services. `examples/keel-e2e/` (two service repos and an operations repo) goes from nothing to `verify`, and a test runs it against mocked providers.

Defaults confirmed in the docs:
- the post-deploy check waits 10 minutes and allows 0 new Sentry issues; each service can override both;
- Sentry release names are `<service>@<version>`;
- keel generates `health.yml` whenever `keel.yml` has a `service` section;
- the recommended operations CI checks every service repo out next to it and reads the latest `health.yml` directly.

Upgrading from 0.3.0: nothing to change. `health.yml` files with `version: 1` keep working. keel 2.3.0 and later generate schema 1.1 files, which need keel-stack 0.4.0.

### Added
- **End-to-end keel example** in `examples/keel-e2e/`: two service repos, each with a `keel.yml` in keel's actual format and the `health.yml` keel's generator produces from it, and an operations `stack.yml` that reads both through `health_sources`. Its README walks from nothing to `verify`, and `tests/test_keel_e2e.py` runs the whole flow against mocked Sentry, Better Stack and Feishu (plan → apply → L2 → Sentry release → L3 → verify). The startup quickstart points to it.
- **health.yml schema identity and version.** The health schema has a stable `$id` (`https://github.com/brizenchi/keel-stack/schemas/health/v1.json`) and `x-schema-version: "1.1"`, so `keel` can name the exact contract it generates. `docs/health-contract.md` §12 lists which changes are compatible (minor) and which are breaking (new major `version`).
- **Files generated by keel are recognised.** An optional top-level `generated_by: {tool, version, source, schema_version}` block is accepted, and a `# Generated by keel …` (or `由 keel 生成`) header comment is recognised too. Such files are read without warnings. `doctor` and `plan` show where each service's declaration came from (`来源：keel 生成` / `手写 health.yml` / `stack.yml 内联声明`), and their JSON output carries it as `origin`.
- **`health_sources` in `stack.yml`: many service repos at once.** List files, directories or globs (for example `../services/*/ops/health.yml`); every `health.yml` found becomes a managed service, named by its `service.name`. A `services[]` entry with the same name can still add inline fields. `plan` and `doctor` list what each entry found and what went wrong: entries that match nothing (`❌ 找不到`), files with the wrong format version (`⛔ 版本不匹配`), invalid files and duplicate names. Those files are skipped, so the other services are still planned, and `plan --fail-on drift` exits 1 until they are fixed.
- **Clearer version errors.** A `health.yml` with `version: 2` says it is newer than this keel-stack supports. A file generated for a newer schema minor (`generated_by.schema_version`) that fails validation says to upgrade keel-stack.

### Changed
- **`docs/keel-integration.md` rewritten for hosted services.** `keel.yml` is the only service configuration. keel generates `health.yml`; keel-stack runs plan / apply / verify from it; keel's release job registers a Sentry release, which `doctor` sees as L3; and keel's post-deploy check uses the health endpoints and the number of new Sentry errors, without a self-hosted Prometheus. The PromQL contracts (A: exported alert rules, C: PromQL post-deploy gate) and Grafana deploy annotations moved to a *Self-hosted option* section and still work. README (English and Chinese) updated to match.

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

[0.4.0]: https://github.com/brizenchi/keel-stack/releases/tag/v0.4.0
[0.3.0]: https://github.com/brizenchi/keel-stack/releases/tag/v0.3.0
[0.2.0]: https://github.com/brizenchi/keel-stack/releases/tag/v0.2.0
[0.1.0]: https://github.com/brizenchi/keel-stack/releases/tag/v0.1.0
