# Integrating with `keel`

`keel` and `keel-stack` split the work:

| | `keel` (v3) | `keel-stack` |
|---|---|---|
| Job | Code review: whether a pull request can merge (CI gates, architecture rules, PR contract, release tagging) | Detection and notification: which signals alert, at which level (P0 / P1 / P2), and which webhooks each level goes to |
| Lives in | Each service repository (`keel.yml`) | The operations repository (`stack.yml`, `.env`) |
| Sends notifications | No (removed in keel 3.0) | Yes, through alert-relay |
| Watches production | No (probes and post-deploy checks were removed in keel 3.0) | Yes: probes, heartbeats, provider events, metrics |

There is no file shared between the two. keel 3.0 removed the `service:` section of `keel.yml` and the generated `ops/health.yml`, so keel-stack v0.10.0 removed `health_sources` and the health contract too. Each service is declared once, under `projects:` in `stack.yml`.

## Failed CI on the main branch

keel no longer sends CI notifications. A failed or timed-out workflow run on a repository's default branch reaches the team through keel-stack's `github` provider:

```yaml
# stack.yml (operations repository)
notify:
  P0: ["${ALERT_WEBHOOK_P0}"]
  P1: ["${ALERT_WEBHOOK_P1}"]
  P2: ["${ALERT_WEBHOOK_P2}"]

resources:
  github-org:
    provider: github
    credentials: { webhook_secret: "${GITHUB_WEBHOOK_SECRET}" }
    used_by: [orders-api]

projects:
  orders-api:
    tier: critical                  # failed CI -> P0 (otherwise P1)
    repos: [acme/orders-api]
    probes: [https://orders.example.com/healthz]
```

In GitHub, add a repository or organization webhook:
- Payload URL `<hub.public_url>/ingest/github`, no token: the relay accepts only events signed with the webhook secret (`X-Hub-Signature-256`);
- content type `application/json`;
- secret: the value of `GITHUB_WEBHOOK_SECRET`;
- events: only "Workflow runs".

Failures and timeouts on the default branch alert; the next success of the same workflow resolves the alert. Runs triggered by pull requests and runs on other branches are ignored. A repository missing from `projects.<name>.repos` arrives as P2, and the card says it is not registered. The step-by-step version is in the quickstart, [§3.5](notification-hub-quickstart.md#35-github主分支-ci-失败通知), and every build lists it in `generated/hub/RUNNING.md`.

## Moving from keel 2.x

| keel 2.x | Now |
|---|---|
| `notify:` in `keel.yml`, `notify.yml`, the `notify-failure` job | keel-stack `github` provider (above) |
| `probes:` / `probes.yml`, `keel check --probes` | `projects.<name>.probes` and `heartbeats` in `stack.yml` |
| `post-deploy-verify.yml` (health, Sentry new issues, PromQL gate) | Not replaced by keel-stack: it does not gate deployments. Probes and Sentry events alert after the fact |
| `service:` section, `ops/health.yml`, `health_sources` | `projects:` in `stack.yml` |
