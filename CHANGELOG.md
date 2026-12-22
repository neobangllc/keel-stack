# Changelog

All notable changes to `keel-stack` are documented in this file.

## [0.1.0] - Unreleased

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

### Fixed
- `cloud-hybrid` preset no longer leaks its `otlp-external` placeholder `external_endpoint` (`https://otlp.example.com/...`) into a slot the user switches to another provider (`honeycomb`, `aws-amp`, `aliyun-sls`, `grafana-cloud`) without an explicit endpoint; that provider's own default endpoint is used instead.
