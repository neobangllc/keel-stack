# AGENTS.md — `keel-stack` Repository Guide

## Purpose & Boundary
`keel-stack` is format checks and configuration scaffolding for a team's alerting. One `stack.yml` decides severities and which webhooks each level goes to (`notify: {P0, P1, P2}`), one `.env` holds connection keys, and everything else is done by people.
- **Detection + notification:** configurable probes (`probes:`: http / tcp / dns / tls on blackbox_exporter; scripts and plugins such as LLM health on keel-prober) and provider events / metrics, all ending in Alertmanager → alert-relay → the level's webhooks.
- **The CLI has exactly three commands:** `init` (a starter `stack.yml` and `.env.example`), `validate` (offline format checks) and `build` (native configs in `generated/hub/` plus `RUNNING.md`).
- **It never connects to anything:** not providers, not Prometheus / Alertmanager / alert-relay (since v0.8.0). It never deploys anything either: no Compose, no containers, no reference deployment files (since v0.7.0).
- **Manual equivalents** for the removed `doctor` / `verify` / `silence` / `digest` / `deploy` / `plan` / `apply` live in `RUNNING.md` and `docs/notification-hub-run.md`: curl, amtool, mimirtool and per-resource checklists.
- **`keel`** (v3) only reviews code: `keel.yml`, CI gates, release tagging. It sends no notifications; failed CI on a default branch reaches the team through keel-stack's `github` provider. There is no shared file between the two (the `health.yml` contract and `health_sources` were removed in v0.10.0).

## Directory Layout
- `.keel-stack/schema.json` — Draft-07 JSON Schema for `stack.yml`. Keep in lockstep with `keel_stack/config.py` and `keel_stack/hub/model.py`.
- `bin/keel-stack` & `install.sh` — CLI entrypoint and Linux/macOS installer.
- `keel_stack/` — the CLI (`cli.py`: three commands plus one-line hints for removed ones), `init.py` and its `templates/` (minimal, team = `examples/notification-hub`), `validate.py`, stack.yml resolution (`config.py`), the reliable notifier and channel registry (`notify.py`, used by alert-relay), and the event ingest engine (`ingest.py`, stdlib only).
- `keel_stack/hub/` — Notification hub model and generator (`build`).
  - `probes.py`: configurable probes (types in the `PROBE_TYPES` registry; validation, blackbox modules, prober config, rules). Probe plugins are data + scripts in `plugins/<name>/` (built-in: `llm-anthropic`, `llm-openai-compatible`); they run inside keel-prober, never in the CLI.
  - `model.py` holds the model and `render.py` the shared renderers.
  - Deploy targets live in `targets/` (a registry).
  - Provider modules (`providers/*.yml`, including the `checklist` printed in RUNNING.md) and event mappings (`mappings/*.yml`) are data files.
  - Pinned images: `images.py`.
  - Design and seam contracts: `docs/notification-hub.md` §18.
- `services/alert-relay/` — Zero-dependency Python HTTP alert router and the hub's edge (ingest, P2 digest, heartbeats, watchdog, `/-/reload`). Delivery logic lives only in `keel_stack/notify.py` (bundled as `keel_notify.py`), and event mapping only in `keel_stack/ingest.py` (bundled as `keel_ingest.py`). Never re-implement either in `app.py`.
  - `Dockerfile` builds the published public image `ghcr.io/neobangllc/keel-stack-relay:<version>` (base image pinned by digest; Dependabot updates it and the SHA-pinned Actions); `.github/workflows/release-image.yml` builds and pushes it on `v*` tags.
  - Fail closed: the relay refuses to start without `ALERT_RELAY_INGEST_TOKEN` and `ALERT_RELAY_ADMIN_TOKEN`; a mapping with `verify` and an empty secret rejects its events; outbound HTTP never follows redirects; external text on cards is marked with `notify.untrusted()` and escaped by each channel's `escape()`.
- `services/prober/` — keel-prober: zero-dependency runner for script and plugin probes (`ghcr.io/neobangllc/keel-stack-prober:<version>`, built by the same release workflow). Refuses to start without `KEEL_PROBER_TOKEN`; a scrape never runs a check.
- `examples/` — Reference `stack.yml` files, each with its `.env.example` (notification hub team setup and local demo). The team template in `keel_stack/templates/team` must equal `examples/notification-hub` (a test enforces this).
- `docs/` — Notification hub (quickstart, connecting deployed components, design), keel integration, configuration reference.

## CLI rules
- Only `init`, `validate` and `build`. No command may open a network connection or read credential values. Removed commands print one line and exit 2 (`cli.REMOVED`).
- `build` always runs `validate` first. `validate` must stay offline and deterministic.
- `tests/` — The verification suite (`tests/run.sh`). `tests/upstream_validate.py` validates generated configs with the pinned `promtool` / `amtool` / `blackbox_exporter`. `tests/install_upstream_tools.sh` must stay in lockstep with `keel_stack/hub/images.py`. `tests/e2e/docker-compose.yml` is **test-only** (CI job `hub-e2e`); it is not documentation and is not shipped.

## Invariants (Must Never Break)
1. **No deployment in keel-stack.** Do not add Compose files, container start-up or reference deployment manifests to the package or the docs. The only Compose file lives under `tests/e2e/`.
2. **Never edit `generated/` as a source of truth.** It is gitignored and rendered deterministically by `keel-stack build`.
3. **Fail closed.** No relay endpoint other than `/healthz` / `/readyz` works without a token, and no signature check passes with an empty secret. Removed configuration keys are rejected by `validate` with what to write instead, never silently ignored.

## Notification hub rules
- No branching on provider, channel or target names in core code (`ingest.py`, `validate.py`, `init.py`, `hub/model.py`, `hub/render.py`, `hub/build.py`, `hub/cli_hub.py`). Names appear only in the registries (`notify.CHANNELS`, `hub.targets.TARGETS`) and in data files. `tests/test_hub.py` enforces this.
- A new provider, channel or target must pass its seam's shared conformance test (`docs/notification-hub.md` §18).
- `keel-stack build` output never contains a credential value. Generated configs read secret files from `hub.secrets_dir`.

## Credentials
- `stack.yml` holds only `${VAR}` references; `validate` rejects plaintext values and checks `.env.example` lists every variable. keel-stack never reads the values. Tests never call external services.

## Verification Before Commit
Run `bash tests/run.sh` and make sure every check passes, including linkcheck. Upstream binary validation (`promtool`, `amtool`, `blackbox_exporter`) is skipped locally when the tools are missing; install them with `bash tests/install_upstream_tools.sh <dir>` and put `<dir>` on `PATH`. CI always requires them, and also runs `tests/hub_compose_e2e.sh` against test-only components.
