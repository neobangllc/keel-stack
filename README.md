# keel-stack

**Connect the services your team already runs, and prove alerts arrive.** keel-stack does not deploy anything: you run Prometheus, Alertmanager, exporters and alert-relay (or use Grafana Cloud), and buy hosted services such as Sentry and Better Stack. keel-stack generates their configuration, wires the hosted providers, and checks the whole path end to end.

[English](README.md) | [简体中文](README.zh-CN.md)

## Two parts

**1. Alert notification hub** (small teams, Feishu first). Numeric checks and provider events are graded P0/P1/P2 and delivered to Feishu, Slack, Telegram or Discord:
- numeric checks: disk, quota, probes, certificates, heartbeats;
- provider events: Sentry, Stripe, notification emails.

```bash
keel-stack build [--reload]   # stack.yml (hub:) -> native configs in generated/hub/ for YOUR Prometheus, Alertmanager, exporters, alert-relay
keel-stack doctor             # components reachable? rules loaded? routes merged? relay config current? every severity has an exit?
keel-stack verify --yes       # one drill alert per severity, through Alertmanager -> relay -> your channels
```

Docs:
- [quickstart, with a Grafana Cloud free-tier demo (中文)](docs/notification-hub-quickstart.md)
- [connecting already-deployed components (中文)](docs/notification-hub-run.md)
- [design, decisions, interfaces (中文)](docs/notification-hub.md)
- [example](examples/notification-hub/README.md)

The relay ships as an image: `ghcr.io/brizenchi/keel-stack-relay:<version>` (amd64 and arm64; private like this repository, so `docker login ghcr.io` first).

**2. Hosted providers and the service health contract.** `stack.yml` says which provider covers each capability and where alerts go. Each service's `health.yml` says what the service needs; [`keel`](https://github.com/brizenchi/keel) generates it from `keel.yml`.

```bash
keel-stack plan               # like Terraform, without a state file: what is missing / would be created / would change (read-only)
keel-stack apply              # Sentry project + webhook + alert rules, Better Stack monitors + heartbeats (asks first; --yes in CI)
keel-stack doctor --health    # which level (L0-L3) each service reaches, with next steps
keel-stack verify --health --yes
```

Without a `hub:` block, `doctor` and `verify` run the health checkup directly. Credentials are always `${VAR}` references; the values come from the environment or `.env` and are never written to a file.

| Capability | Provider plugins (plan / apply) |
|---|---|
| Uptime checks | Better Stack: monitors created |
| Heartbeats | Better Stack: heartbeats created |
| Error tracking | Sentry: project, webhook to alert-relay, new-issue rules (per service with `tag_key`) |
| Alert delivery | Feishu: webhook per route checked; delivery proven by `verify` |
| Deploy markers | Sentry releases (checked) |

Start here: [10-minute startup guide (中文)](docs/startup-quickstart.md) · [health contract, plan / apply](docs/health-contract.md) · [integrating with keel](docs/keel-integration.md)

## Install

```bash
git clone https://github.com/brizenchi/keel-stack.git && cd keel-stack && git checkout v0.7.0
./install.sh                  # links ~/.local/bin/keel-stack (needs Python 3.10+ with PyYAML, or uv)
keel-stack --version
```

## Not part of keel-stack (since v0.7.0)

keel-stack does not run Docker Compose or any other deployment. The bundled self-hosted stack is gone: `sync` / `up` / `down` / `init` / `status`, presets, the OTel Collector, VictoriaMetrics, Loki, Tempo, Grafana, the dashboards and the language starters. The removed commands print a migration hint. Migration notes are in the [CHANGELOG](CHANGELOG.md).

## Documentation
- [Configuration and CLI reference](docs/configuration.md)
- [Notification hub quickstart (中文)](docs/notification-hub-quickstart.md) · [connecting deployed components (中文)](docs/notification-hub-run.md) · [design (中文)](docs/notification-hub.md)
- [10-minute startup guide, hosted providers (中文)](docs/startup-quickstart.md)
- [Service health contract (`health.yml`)](docs/health-contract.md)
- [Integrating with `keel`](docs/keel-integration.md)
- [Examples](examples/notification-hub/README.md) · [Changelog](CHANGELOG.md) · [License](LICENSE)
