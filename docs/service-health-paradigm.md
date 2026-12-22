# Design Proposal: The Service-Health Paradigm

> Status: **proposal only**. Nothing here is implemented yet. It is for owner review; open questions are in §8.

## 1. Principle

**keel-stack is a service-health paradigm that does not depend on specific components.**

It defines:

- what "a healthy service" means,
- how a service declares and joins that definition (the **health contract**),
- how health turns into objectives, alert levels and views.

Storage engines, query languages, rule engines, dashboards and chat tools are **replaceable implementations** behind that paradigm. They are not how keel-stack is organized.

Scope is the **service**. Hosts, servers and clusters are out of scope; see #8. A signal belongs in keel-stack only if it answers *"is this service healthy for the people and systems that depend on it?"*

## 2. The health model (what "healthy" means)

Every service is described by the same set of **health dimensions**. Each is defined by meaning, not by a backend metric or query.

| Dimension | Question it answers | Standard SLI shape | Typical source (any implementation) |
|---|---|---|---|
| **Availability** | Can consumers reach it and get a correct answer? | good / valid requests (non-5xx ratio); probe success ratio | server request telemetry; synthetic probes |
| **Latency** | Is it fast enough? | share of requests faster than threshold *T*; p95/p99 for views | server request duration histogram |
| **Errors** | Is it failing internally? | 5xx ratio; unhandled exception rate | request telemetry; error/exception events |
| **Saturation** | Is it running out of its *own* resources? | service container memory vs limit, restarts/OOM, CPU throttling; queue backlog; connection-pool use | service runtime / app metrics (never host totals) |
| **Dependencies** | Are the things it needs healthy, as seen *by this service*? | per-dependency availability / latency / errors, attributed to the consumer | client-side telemetry; dependency checks (DB, cache, external API, queue) |
| **Probes** | Does it look healthy from outside? | liveness, readiness, synthetic journeys, TLS validity days | probe runner |
| **Freshness** | Is scheduled/background work actually completing? | age of last successful run vs max age | heartbeats from cron jobs and workers |
| **Change** | Did something just change? (context, not an SLI) | deploy / release / config events | deploy markers (keel Contract B) |

**Health state.** For each service, the engine computes one state from SLIs against objectives:

| State | Meaning |
|---|---|
| `healthy` | All objectives met |
| `degraded` | An objective is burning error budget, or a dependency is degraded |
| `unhealthy` | Availability lost, or an objective breached at fast burn |
| `unknown` | Required signals are missing. **Absence of data is itself a signal**, never treated as "healthy" |

**Objectives (SLOs).** Each SLI gets an objective and a window, for example availability 99.9% over 28d, or 95% of requests faster than 300ms. Alerting is **multi-window burn-rate** on those objectives, not static thresholds on raw metrics.

**Alert levels are derived, not hand-set:**

| Level | When | Delivery |
|---|---|---|
| **P0** (page) | A user-facing objective at fast burn, or availability lost, on a critical-tier service | Page or urgent channel |
| **P1** (act today) | Slow burn, degraded state, a dependency degraded, a freshness breach | Team channel |
| **P2** (digest) | Saturation trends, TLS expiry beyond N days, signals going `unknown` on low tiers | Grouped digest |

Level = f(service **tier** × dimension × burn rate). Root-cause suppression follows the model rather than component names:

- A dependency `unhealthy` suppresses the consumer's symptom alerts for that dependency.
- A saturation event (OOM / crash loop) suppresses the same service's latency and error alerts.
- A failing probe suppresses its own latency alert.

## 3. The health contract (how a service joins)

A service joins by **declaring** itself and **emitting** standard signals. It never names a backend.

### 3.1 Declaration

```yaml
services:
  - name: billing-api
    tier: critical                  # critical | standard | best-effort -> drives alert levels
    owner: team-payments            # routing
    runbook: https://docs.example.com/runbooks/billing-api
    probes:
      liveness: https://billing.example.com/healthz
      readiness: https://billing.example.com/readyz
    objectives:                     # optional; tier defaults apply when omitted
      availability: 99.9%
      latency: { threshold: 300ms, target: 95% }
    dependencies:
      - { name: postgres-main, kind: database, critical: true }
      - { name: stripe-api,    kind: external-api }
    heartbeats:
      - { name: nightly-invoice-run, max_age: 26h }
```

Today this lives in `stack.yml` `services:`. Where it should live long term is open question 1.

### 3.2 Emission contract (backend-neutral)

| Signal | Contract |
|---|---|
| Identity | OTLP resource `service.name` = declared `name` (mapped to the `service` label: keel Contract A) |
| Requests | OTel HTTP/RPC server semantic conventions (`http_server_requests_total`, `http_server_request_duration_seconds_bucket`: Contract A) |
| Errors | Exceptions through the Sentry-compatible SDK (`SENTRY_DSN`) |
| Probes | `GET /healthz` (liveness), `GET /readyz` (readiness) |
| Heartbeats | A ping on successful completion (push), or a last-success timestamp metric |
| Change | Deploy / release markers (Contract B) |

Apps only ever get `OTEL_EXPORTER_OTLP_ENDPOINT` and `SENTRY_DSN`. The starters in `starters/` implement this contract.

### 3.3 Onboarding levels

| Level | What the service does | Health dimensions covered |
|---|---|---|
| **L0** | Declare name and probe URLs. No code change | Probes, availability from outside |
| **L1** | Add an OTel starter | Availability, latency and errors from real traffic |
| **L2** | Declare dependencies, objectives, heartbeats | Dependencies, freshness, burn-rate alerting, health state |
| **L3** | Traces, logs and deploy markers | Context for diagnosis (deep links, change correlation) |

### 3.4 Conformance

`keel-stack check --live` verifies, per declared service, that every signal its level requires is actually arriving. A missing signal is reported as **contract non-conformance**, not silently ignored.

## 4. Implementations are replaceable

### 4.1 Architecture layers

```
Health contract (declarations + emission)          <- what services provide
        |
Paradigm engine (core)                              <- owns the model: SLIs, objectives, burn-rate
  - compiles declarations into SLIs, objectives,       alert policy, health state, suppression, views
    alert policy, health state, views                  and all guardrails
  - enforces guardrails
        |
Capability ports                                    <- what the engine needs from "something"
  ingest | sli-store+query | alert-eval | probe | error-sink | notify | view | context
        |
Implementations (adapters)                          <- any component that fulfils a port
```

**Ports** are capabilities, not products:

| Port | The engine needs to… |
|---|---|
| `ingest` | Receive OTLP, apply guardrails (memory limiting, cardinality guard on SLI series, PII scrub), and route to the other ports |
| `sli-store+query` | Store SLI time series and evaluate a backend-neutral SLI expression |
| `alert-eval` | Evaluate burn-rate / state rules on a schedule and emit alert events |
| `probe` | Run liveness, readiness and synthetic checks, and report results as SLIs |
| `error-sink` | Accept exception events per service and release |
| `notify` | Deliver an alert event to a channel and confirm receipt |
| `view` | Render the health views generated from the model |
| `context` *(optional)* | Deep links to logs and traces for a service and time window. **Diagnosis, not health** |

**The adapter contract** (sketch):

```python
class Adapter(Protocol):
    name: str
    api_version: int
    ports: set[str]                 # e.g. {"sli-store+query"} or {"notify"}
    options_schema: dict            # JSON-Schema fragment, merged into the generated stack.yml schema
    def validate(self, opts, ctx) -> list[Issue]: ...
    def render(self, opts, ctx) -> Rendered: ...   # runtime units, files, ingest exporters; core applies hardening
    def compile(self, ir, opts) -> str: ...        # sli-store+query / alert-eval: SLI IR -> native expression
    def checks(self, rendered) -> list[Check]: ... # upstream validation commands
    def probe_live(self, opts, ctx) -> list[Probe]: ...
```

**SLI intermediate representation.** SLIs are defined in a small backend-neutral IR:

- `ratio(good, valid)`
- `threshold(histogram, T)`
- `freshness(last_success, max_age)`
- `probe(success)`

An adapter compiles the IR to its native language. PromQL is **one dialect**, used today, and not part of the contract.

### 4.2 Today's components, re-filed under ports

| Port | Current implementations |
|---|---|
| `ingest` | OTel Collector (guardrails today: `memory_limiter`, cardinality guard, PII scrub, tail sampling) |
| `sli-store+query` | VictoriaMetrics, Prometheus, AWS AMP, Grafana Cloud, Datadog, generic OTLP |
| `alert-eval` | vmalert / Prometheus rules + Alertmanager grouping |
| `probe` | Blackbox, Uptime Kuma |
| `error-sink` | GlitchTip, Sentry SaaS / external |
| `notify` | `alert-relay` with Feishu, Slack, PagerDuty, generic webhook (`keel_stack/notify.py`) |
| `view` | Grafana with generated dashboards |
| `context` | Loki, ClickHouse, Aliyun SLS (logs); Tempo, Jaeger, Honeycomb (traces) |
| Saturation / dependency sources | cAdvisor (service containers), Postgres / Redis exporters (dependencies), heartbeat pings |
| Not part of the paradigm | Caddy, which is transport security for the ports |

Logs and traces move from top-level "slots" to the optional `context` port: they explain health, they do not define it.

## 5. Gap analysis (current code against the paradigm)

The earlier draft's G1–G7 are folded in here.

| # | Gap | Today | Paradigm target |
|---|---|---|---|
| P1 | **The service model is thin** | `services:` drives probes, a route and an optional runbook. There is no tier, no dependencies, no objectives, and no health state. Health is "whatever alerts exist" | Declarations compile to SLIs, objectives, burn-rate alerts and a health state per service |
| P2 | **SLIs are backend expressions** *(was G4)* | PromQL strings hardcoded in `metrics_rules.py` and the dashboards. Cross-signal features key off `has_loki` / `has_tempo` | A backend-neutral SLI IR, compiled by adapters. Features are gated on ports |
| P3 | **The organization is by component** *(was G1, G2)* | About 150 `provider ==` branches across 8 files, and a closed enum set | Adapters behind ports. Core never names a product |
| P4 | **Guardrails are enforced after the fact** *(was G3)* | Re-checked by provider name. Extensions bypass hardening | The engine applies guardrails while rendering, and extensions go through the same path |
| P5 | **Uneven validation** *(was G5)* | The upstream gate covers 4 tools | Each adapter declares `checks()`, so coverage grows with adapters |
| P6 | **The schema is hand-maintained** *(was G7)* | `.keel-stack/schema.json` is kept in lockstep with `config.py` by hand | Generated from the core model plus adapter fragments, with a drift check |
| P7 | **Scope leaks** *(was G6)* | Host monitoring by default; logs and traces as peers of health signals | Host removed (#8). Logs and traces become optional `context` |
| P8 | **Alert levels are set by hand per rule** | `severity` labels written per alert | Levels derived from tier × dimension × burn rate. Suppression follows dependencies |

## 6. Phased plan

Each phase is shippable on its own.

0. **Scope (#8).** Remove host and server monitoring.
1. **Health model on today's implementation.**
   - Extend the `services:` declaration (tier, objectives, dependencies, heartbeats).
   - Compile it to SLI recording rules, multi-window burn-rate alerts and a per-service health state. Use the current dialect (PromQL) internally.
   - Add one generated "service health" view per service.
   - Golden-snapshot tests first. Existing configs render unchanged unless they opt in.
2. **SLI IR and ports, with zero behaviour change.**
   - Introduce the IR and move today's components behind port adapters. Snapshots must stay byte-identical.
   - The engine takes ownership of guardrails and hardening.
   - Generate the schema.
   - Adapters declare upstream `checks()`.
3. **Conformance and derived alerting.**
   - `check --live` contract conformance per service.
   - Alert levels derived from tier.
   - Dependency-aware suppression.
   - Logs and traces become the optional `context` port.
4. **Proof of neutrality and external adapters.**
   - A second `sli-store+query` dialect, end to end (for example Datadog, or an OTLP-native store).
   - An external adapter loading mechanism and a guide to writing an adapter.

## 7. What stays fixed across every implementation

- The health contract (§3) and keel Contracts A / B.
- The guardrails: memory limiting at ingest, no high-cardinality IDs on SLI series, PII scrub on context signals, hardened runtime units, explicit retention on anything stored locally.
- Health state semantics, including `unknown` on missing data, and the alert-level rules.

## 8. Open questions for the owner

1. **Where does the declaration live?**
   - Option a: central `stack.yml` `services:`, as today.
   - Option b: a per-service `health.yml` owned by the service repo and exported by `keel`, like Contract A rules.
   - Option c: both, with the repo file taking precedence.
2. **Contract C, reframed.** Today keel's post-deploy gate needs a PromQL `/api/v1/query` endpoint. Under the paradigm it should ask for **health state**, for example `GET /api/v1/services/<name>/health`. That would make PromQL an implementation detail. Should we change Contract C with keel (`brizenchi/keel#1`)?
3. **Default objectives per tier.** For example: critical = 99.9% availability and p95 under 300ms; standard = 99.5% and 1s; best-effort = probes only. Or no defaults until a service declares objectives?
4. **Logs and traces.** Confirm they are `context` only, and never inputs to health state.
5. **Adapter loading and stability.** How should external adapters load (Python entry points or a `providers_dir:`)? From which release is `api_version: 1` stable?
6. **Dependency health source.** Measure from the consumer side only (client telemetry), or also run independent dependency checks (today's Postgres / Redis exporters)?
