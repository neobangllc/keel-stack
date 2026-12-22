# Changelog

All notable changes to `keel-stack` are documented in this file.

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

[0.1.0]: https://github.com/brizenchi/keel-stack/releases/tag/v0.1.0
