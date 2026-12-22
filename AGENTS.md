# AGENTS.md — `keel-stack` Repository Guide

## Purpose & Boundary
`keel-stack` is the cloud-agnostic Docker runtime health and observability companion to `keel`.
- **`keel`** owns GitHub code quality, CI gates, architecture boundaries, release workflows, and vendor-agnostic observability contracts (A / B / C).
- **`keel-stack`** owns the runtime observability bus (OpenTelemetry Collector + Grafana), 6 pluggable storage/alerting slots, Docker Compose orchestration, `alert-relay`, and drop-in SaaS language starters.

## Directory Layout
- `.keel-stack/schema.json` — Draft-07 JSON Schema for root `stack.yml`. Keep in lockstep with `keel_stack/config.py`.
- `bin/keel-stack` & `install.sh` — CLI entrypoint and Linux/macOS installer.
- `keel_stack/` — Python 3 CLI, preset/config resolution, reliable notifier (`notify.py`), renderers (`renderers/`), and built-in Grafana JSON dashboards (`dashboards/`).
- `services/alert-relay/` — Zero-dependency Python HTTP alert router & Dead-Man's-Switch service. Delivery logic lives only in `keel_stack/notify.py` (bundled into the rendered build context as `keel_notify.py`); never re-implement it in `app.py`.
- `starters/` — Drop-in Go, Node/TS, Python starters and Docker Compose app snippet.
- `examples/` — Reference `stack.yml` configurations and sample `keel` Contract A rules.
- `docs/` — Architecture, configuration, provider switching, onboarding, `keel` integration, and operations runbooks.
- `tests/` — Automated verification suite (`tests/run.sh`, `tests/test_suite.py`, `tests/upstream_validate.py`, `tests/linkcheck.py`). `tests/install_upstream_tools.sh` pins the upstream validator binaries and must stay in lockstep with the image tags in `keel_stack/`.

## Invariants (Must Never Break)
1. **Never edit `generated/` as a source of truth** — `generated/` is gitignored and deterministically rendered by `keel-stack sync`.
2. **All 5 stability & security guardrails must hold on every rendered preset**:
   - Every OTel Collector pipeline starts with `memory_limiter`.
   - Metrics pipeline strips high-cardinality IDs (`tenant_id`, `user_id`, `request_id`, `trace_id`, `session_id`, `email`, `raw_url`) while Traces/Logs keep them.
   - Traces/Logs pipelines scrub PII keys.
   - Every generated Compose service sets `restart: unless-stopped`, `mem_limit`, `logging` (`json-file`, `20m` x `3`), and `healthcheck`.
   - Local storage slots enforce explicit retention limits.
3. **Contracts A / B / C alignment with `keel` (`brizenchi/keel#1`)**:
   - Contract A: `ops/keel-alert-rules.yml` metric names (`http_server_requests_total`, `http_server_request_duration_seconds_bucket`) and `service` label mapping in OTel Collector.
   - Contract B: Grafana dashboard deployment annotations query tag `deploy` (plus `deployment`, `release`).
   - Contract C: Standard PromQL `/api/v1/query` endpoint with optional Bearer token auth via Caddy.

## Verification Before Commit
Run `bash tests/run.sh` and ensure 100% of checks pass (including real `docker compose config --quiet` checks and linkcheck). Upstream binary validation (`promtool`, `amtool`, `blackbox_exporter`, `otelcol-contrib validate`) is skipped locally when the tools are missing; install them with `bash tests/install_upstream_tools.sh <dir>` and put `<dir>` on `PATH` to run it. CI always requires it.
