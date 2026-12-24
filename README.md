# keel-stack

**Format checks and configuration for a team's alerting.** One `stack.yml` decides severities (P0/P1/P2) and where notifications go. One `.env` holds the connection keys of the components and services. keel-stack checks the format and generates native configs. Everything else is done by people: running Prometheus, Alertmanager, the exporters and alert-relay, wiring providers, reloading, test alerts and silences. The CLI never connects to anything.

[English](README.md) | [简体中文](README.zh-CN.md)

## Three commands

```bash
keel-stack init [--example minimal|team]   # starter stack.yml (commented) + .env.example; never overwrites without --force
keel-stack validate [--json] [--strict]    # offline: schema, providers registered, used_by, routes/channels, P0/P1/P2 thresholds,
                                           # mapping files, ${VAR}-only credentials, .env.example lists every variable
keel-stack build [--check]                 # validate, then native configs in generated/hub/ + RUNNING.md
```

`generated/hub/` holds configs for your already-deployed components:
- Prometheus (or VictoriaMetrics / Mimir): scrape jobs and rules;
- Alertmanager: routes and inhibition;
- blackbox / json_exporter;
- alert-relay;
- Grafana Alloy, for the Grafana Cloud target.

`RUNNING.md` lists what to do by hand:
- mounts and secret files;
- reload with `curl -XPOST …/-/reload`;
- test alerts, one per severity, with `curl POST <alertmanager>/api/v2/alerts`;
- silences with `amtool`;
- sending the P2 digest now with `curl POST <relay>/digest/flush`;
- the Grafana Cloud upload with `mimirtool`;
- a wiring checklist per resource (what to set up at Sentry, Stripe, GitHub, Supabase, …).

What gets alerted, and where:
- numeric checks: disk, quota, probes, certificates, heartbeats;
- provider events: Sentry, Stripe, failed CI on GitHub default branches, notification emails;
- graded P0/P1/P2 and delivered to Feishu, Slack, Telegram or Discord.

The relay ships as an image: `ghcr.io/brizenchi/keel-stack-relay:<version>` (amd64 and arm64; private like this repository, so run `docker login ghcr.io` first).

## Docs
- [Quickstart (中文)](docs/notification-hub-quickstart.md): init → validate → build → connect, with a Grafana Cloud free-tier demo
- [Connecting already-deployed components (中文)](docs/notification-hub-run.md): mounts, reload, manual checks, Dokploy / Kubernetes / existing Prometheus
- [Design, decisions and interfaces (中文)](docs/notification-hub.md)
- [Configuration and CLI reference](docs/configuration.md)
- [Service health contract (`health.yml`)](docs/health-contract.md) · [Integrating with `keel`](docs/keel-integration.md)
- [Examples](examples/notification-hub/README.md) · [Changelog](CHANGELOG.md) · [License](LICENSE)

## Install

```bash
git clone https://github.com/brizenchi/keel-stack.git && cd keel-stack && git checkout v0.9.0
./install.sh                  # links ~/.local/bin/keel-stack (needs Python 3.10+ with PyYAML, or uv)
keel-stack --version
```

## Removed

- **v0.8.0:** every command that connected to something: `doctor`, `verify`, `silence`, `digest`, `deploy`, `plan`, `apply`, `setup`, `notify-test`, plus `build --reload` and `hub.admin`. `check` is renamed `validate`.
- **v0.7.0:** the self-hosted stack (`sync`, `up`, `down`, `status`, presets, Compose).

Removed commands print a one-line hint pointing at the manual equivalent and exit with code 2. Migration notes are in the [CHANGELOG](CHANGELOG.md).
