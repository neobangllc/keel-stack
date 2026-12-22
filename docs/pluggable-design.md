# Design Proposal: keel-stack as a Pluggable Service-Health Paradigm

> Status: **proposal only**. Nothing here is implemented yet. Phase boundaries and open questions are listed for owner review.

## 1. Goal

keel-stack should be a **pluggable monitoring paradigm for service health** (not server health):

- **Fixed contracts.** Apps only ever see `OTEL_EXPORTER_OTLP_ENDPOINT` + `SENTRY_DSN`. `keel` integrates through Contracts A / B / C. Every rendered stack keeps the 5 guardrails ([architecture.md](architecture.md)).
- **Swappable implementations.** Every backend (metrics, traces, logs, errors, probes, notify, ingress) is a plug-in that satisfies those contracts. Adding or replacing one should not require editing core files or forking.
- **Service-first defaults.** The default view and alerting are organized around declared `services:` (RED metrics, probes, SLOs, deploys). Host and container signals are supporting context.

## 2. Where we are today

Things that already work:

- 6 slots plus ingress, each chosen with `<slot>.provider` in `stack.yml`, with a JSON Schema enum and presets.
- The OTel Collector bus decouples apps from backends.
- Escape hatches under `extensions.*` (extra exporters and pipelines, scrape configs, rule and dashboard dirs, compose files).
- Guardrails are checked by `keel-stack check` and the test suite. Rendered configs are validated with the real upstream binaries (`tests/upstream_validate.py`).
- One notifier implementation shared by `alert-relay` and `notify-test` (`keel_stack/notify.py`).

Gaps between that and "pluggable":

| # | Gap | Evidence |
|---|---|---|
| G1 | **Provider knowledge is scattered.** One provider is a set of `if provider == ...` branches in about 8 files. | Roughly 150 provider branches across `config.py` (defaults, `LOCAL_*_PROVIDERS`), `renderers/otel.py`, `compose.py`, `grafana.py`, `storage.py`, `metrics_rules.py`, `cli.py` (check / status / live smoke), and the schema enum. Adding a backend means editing most of them in lockstep. |
| G2 | **Closed set.** Third parties cannot add a provider without forking. | Schema enums are hardcoded, and the dispatch is `if/elif`. `notify.py` is also a closed `if/elif`. |
| G3 | **Guardrails are enforced after the fact, by name.** | Retention checks key off `LOCAL_*_PROVIDERS` name sets. Compose hardening is applied per service by hand in each branch, then re-checked. `extensions.extra_compose_files` and `extra_otel_exporters` get no guardrails. |
| G4 | **Capabilities are implicit.** Cross-signal features hardcode specific backends. | Relay deep links use `has_loki` / `has_tempo` booleans. Grafana correlations hardcode Tempo ⇄ Loki. Dashboards assume PromQL plus specific metric names. CLI live smoke tests special-case VictoriaMetrics, Prometheus, Loki and Tempo. |
| G5 | **Uneven validation.** | The upstream gate covers promtool, amtool, blackbox and otelcol. Loki, Tempo, Caddy, ClickHouse and Jaeger configs are only shape-checked. |
| G6 | **Defaults lean towards host health.** See §5. | `node_exporter` is on by default, with host alerts and inhibition. Dashboard 02 opens with host panels. |
| G7 | **The schema is hand-maintained.** | `.keel-stack/schema.json` must be kept in lockstep with `config.py` by hand (AGENTS.md). |

## 3. Proposed provider interface

Each provider is one module, `keel_stack/providers/<slot>/<name>.py`, that declares a single object. The core owns assembly and guardrails. A provider only describes its own pieces.

```python
class Provider(Protocol):
    slot: str                 # metrics | traces | logs | errors | probes | notify | ingress
    name: str                 # value of <slot>.provider
    api_version: int          # provider API version; core rejects unknown majors
    options_schema: dict      # JSON-Schema fragment for <slot>.* options (merged into stack.yml schema)
    defaults: dict            # option defaults (replaces per-preset hardcoding)
    capabilities: set[str]    # e.g. {"local_storage", "promql", "exemplars", "trace_to_logs", "logql"}

    def validate(self, opts, ctx) -> list[Issue]: ...            # errors / warnings (e.g. aws-amp endpoint)
    def otel_exporters(self, opts, ctx) -> dict[str, dict]: ...   # exporter id -> config; core wires pipelines
    def otel_extensions(self, opts, ctx) -> dict[str, dict]: ...  # e.g. sigv4auth
    def services(self, opts, ctx) -> dict[str, ServiceSpec]: ... # image, command, ports, volumes, healthcheck, mem_limit
    def files(self, opts, ctx) -> dict[str, str]: ...             # generated/<path> -> content
    def datasources(self, opts, ctx) -> list[dict]: ...           # Grafana provisioning entries
    def retention(self, opts) -> str | None: ...                  # required when "local_storage" in capabilities
    def upstream_checks(self, files) -> list[Check]: ...          # binary + args for tests/upstream_validate.py
    def live_probes(self, opts, ctx) -> list[Probe]: ...          # used by `keel-stack check --live`
```

Notifiers get a narrower interface: `build_payload`, `sign`, `validate_receipt`. `send_reliable` (retry, fallback, metrics) stays in core.

**The core owns, and providers cannot opt out of:**

- OTel pipeline assembly. `memory_limiter` always goes first. The cardinality guard runs on metrics only and PII scrub on traces/logs. Provider exporters are appended last. This makes guardrails 1–3 true by construction instead of re-checked afterwards.
- Compose hardening. Core wraps every `ServiceSpec`: `restart: unless-stopped`, logging `json-file 20m×3`, required `healthcheck` and `mem_limit`, and `127.0.0.1` binding. A provider without a healthcheck or memory limit fails `sync`.
- Retention. A provider with `local_storage` must return a non-empty `retention()`.
- Contracts A / B / C. Core requires a `promql` capability on the metrics slot (or an explicit `contract_c: external`), keeps the `service` label mapping, and keeps the `deploy` annotation tags.

**Capabilities drive cross-signal features (G4).** Dashboards, Grafana correlations, relay deep links and live smoke tests declare what they need, for example `requires: [promql, http_server_metrics]` or `[trace_to_logs]`. Core includes them only when the selected providers satisfy that. This replaces the `has_loki` / `has_tempo` booleans and the hardcoded Tempo ⇄ Loki wiring.

**Schema generation (G7).** `.keel-stack/schema.json` is generated from the core schema plus each provider's `options_schema` (`oneOf` keyed by `provider`). A CI drift check, like `sync --check`, replaces lockstep by hand.

**Discovery (G2).** Built-in providers register through a registry. External providers are loaded from one of the following; this is an open question for the owner (§6):
(a) Python entry points (`keel_stack.providers`),
(b) a `providers_dir:` in `stack.yml`,
(c) both.

## 4. Phased plan

Each phase is a few small PRs and is shippable on its own.

1. **Phase 1: internal registry, zero behaviour change (G1).**
   - Add golden-snapshot tests first: rendered `generated/` for every `PROVIDER_COMBOS` entry and example must stay byte-identical.
   - Then move each provider's branches into `keel_stack/providers/...` modules behind the interface. The schema stays hand-written for now.
2. **Phase 2: guardrails and capabilities by construction (G3, G4, G5, G7).**
   - Core-applied Compose hardening and pipeline assembly.
   - Capability-gated dashboards, correlations and deep links.
   - Generated schema with a drift check.
   - Providers declare `upstream_checks`. Loki (`-verify-config`), Tempo, Caddy (`caddy validate`) and others then plug into the existing gate when each provider adds its check, with no separate decision needed.
   - Extensions (`extra_otel_exporters`, `extra_compose_files`) go through the same hardening.
3. **Phase 3: external providers (G2).**
   - Loading mechanism (per §6), provider `api_version` compatibility.
   - A "Writing a provider" guide and one out-of-tree example provider (for example a SigNoz or OpenObserve OTLP backend) tested in CI.
   - Notifier plugins (for example DingTalk, WeCom, Teams).
4. **Phase 4: service-first defaults (G6).**
   - Make `services:` the primary driver: probes, RED alerts, SLO burn-rate rules, per-service dashboard variables and deploy overlays.
   - Move host collectors behind an explicit opt-in (§5), only after owner sign-off, because that changes defaults.

## 5. Defaults that lean towards host/server health (inventory only, nothing changed)

| Item | Where | Note |
|---|---|---|
| `collectors.node_exporter: true` in `minimal`, `full-oss` and `cloud-hybrid` | `keel_stack/config.py` presets | Host metrics run by default. |
| Host alerts `KeelStackHostDown`, `KeelStackHostDiskWarning`, `KeelStackHostDiskCritical` | `renderers/metrics_rules.py` | Host-level paging out of the box. |
| Inhibition: `KeelStackHostDown` silences all `scope=~"container\|host"` alerts | `renderers/metrics_rules.py` | Root-cause model is host first. |
| Dashboard `02 - Docker Container & Host Health` opens with host CPU, memory and root FS panels | `keel_stack/dashboards/02-*.json` | Container panels are service-adjacent. Host panels are not. |
| Presets sized and described by host class (`2C4G`, `4C8G`) | `config.py` and README | Wording only. |
| README tagline "Docker runtime health" | README | Could read "service runtime health". |

Service-level signals that already exist and should become the centre: Contract A RED alerts (`KeelServiceHighErrorRate`, `KeelServiceHighLatencyP95`), blackbox probes from `services[].health_url`, dashboard 01 (RED plus deployments), and cron/worker heartbeats.

## 6. Open questions for the owner

1. **External provider loading:** Python entry points, a `providers_dir:` in `stack.yml`, or both? Should declarative (YAML-only) providers be supported for simple OTLP backends?
2. **Host collectors default:** in Phase 4, make `node_exporter` and the host alerts opt-in (for example a `host-basics` preset)? That changes default behaviour for existing `minimal` / `full-oss` users.
3. **Stability promise:** from which release is the provider API (`api_version: 1`) considered stable for third parties?
4. **Contract C without PromQL:** allow metrics providers without a PromQL endpoint (for example Datadog) with `post-deploy-verify` disabled, or always require one?
