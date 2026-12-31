# keel-stack

**Format checks and configuration for a team's alerting.** One `stack.yml` decides severities (P0/P1/P2) and which webhooks each level goes to. One `.env` holds the connection keys of the components and services. keel-stack checks the format and generates native configs. Everything else is done by people: running Prometheus, Alertmanager, the exporters and alert-relay, wiring providers, reloading, test alerts and silences. The CLI never connects to anything.

[English](README.md) | [简体中文](README.zh-CN.md)

## Three commands

```bash
keel-stack init [--example minimal|team]   # starter stack.yml (commented) + .env.example; never overwrites without --force
keel-stack validate [--json] [--strict]    # offline: schema, providers registered, used_by, notify webhooks, P0/P1/P2 thresholds,
                                           # mapping files, ${VAR}-only credentials, .env.example lists every variable
keel-stack build [--check]                 # validate, then native configs in generated/hub/ + RUNNING.md
```

`generated/hub/` holds configs for your already-deployed components:
- Prometheus (or VictoriaMetrics / Mimir): scrape jobs and rules;
- Alertmanager: routes and inhibition;
- blackbox / json_exporter, and keel-prober for script and plugin probes;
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
- configurable probes ([docs/probes.md](docs/probes.md)): HTTP with method / headers / body and status, body and latency assertions; TCP, DNS, TLS certificates; any script; plugins, including LLM health (`llm-anthropic`, `llm-openai-compatible`);
- numeric checks: disk, quota, certificates, heartbeats;
- provider events: Sentry, Stripe, failed CI on GitHub default branches, notification emails;
- graded P0/P1/P2 and delivered to the webhooks of that level (Feishu, Slack, Telegram, Discord or any JSON webhook, detected from the URL):

```yaml
notify:
  P0: ["${ALERT_WEBHOOK_P0}"]      # several allowed; { url: "${VAR}", at: [ou_xxx] } mentions people
  P1: ["${ALERT_WEBHOOK_P1}"]
  P2: ["${ALERT_WEBHOOK_P2}"]      # one digest a day
```

The relay ships as a public image: `ghcr.io/neobangllc/keel-stack-relay:<version>` (amd64 and arm64). It refuses to start without two tokens: `ALERT_RELAY_INGEST_TOKEN` (senders) and `ALERT_RELAY_ADMIN_TOKEN` (operators, Prometheus).

## Docs
- [Quickstart (中文)](docs/notification-hub-quickstart.md): init → validate → build → connect, with a Grafana Cloud free-tier demo
- [Connecting already-deployed components (中文)](docs/notification-hub-run.md): mounts, reload, manual checks, Dokploy / Kubernetes / existing Prometheus
- [Probes: configurable, scriptable, plugins, LLM health (中文)](docs/probes.md)
- [Design, decisions and interfaces (中文)](docs/notification-hub.md)
- [Configuration and CLI reference](docs/configuration.md)
- [Integrating with `keel`](docs/keel-integration.md): keel reviews code; failed CI on main reaches the team through keel-stack
- [Examples](examples/notification-hub/README.md) · [Changelog](CHANGELOG.md) · [License](LICENSE)

## Install

```bash
git clone https://github.com/neobangllc/keel-stack.git && cd keel-stack && git checkout v0.11.0
./install.sh                  # links ~/.local/bin/keel-stack (needs Python 3.10+ with PyYAML, or uv)
keel-stack --version
```

## Removed

- **v0.10.0:** `health_sources` and the `health.yml` contract (keel v3 no longer generates it), the legacy top-level `services` / `providers` / `credentials` / pre-hub `notify` keys, `hub.routes` / `hub.tiers` / `hub.mentions` (replaced by `notify:`), the shared `ALERT_RELAY_WEBHOOK_TOKEN`, and the relay endpoints `/webhook/sentry` and `/verify/sentry`. `validate` prints what to write instead.
- **v0.8.0:** every command that connected to something: `doctor`, `verify`, `silence`, `digest`, `deploy`, `plan`, `apply`, `setup`, `notify-test`, plus `build --reload` and `hub.admin`. `check` is renamed `validate`.
- **v0.7.0:** the self-hosted stack (`sync`, `up`, `down`, `status`, presets, Compose).

Removed commands print a one-line hint pointing at the manual equivalent and exit with code 2. Migration notes are in the [CHANGELOG](CHANGELOG.md).
