# Example: notification hub

How to use it, step by step (Chinese): [`docs/notification-hub-quickstart.md`](../../docs/notification-hub-quickstart.md). Design and interfaces: [`docs/notification-hub.md`](../../docs/notification-hub.md).

| Path | What it is |
|---|---|
| [`demo/stack.yml`](demo/stack.yml) | 10-minute local demo. No provider account needed: a fake Supabase serves metrics you `PUT` into alert-relay, and signed fake Sentry and GitHub events are sent with curl |
| [`stack.yml`](stack.yml) | A team (`acme`) with three projects. One Supabase is shared by all three. Also Upstash, Resend, Sentry, Stripe, GitHub CI (repos under `projects.<name>.repos`), Better Stack (native), probes and heartbeats. `notify.P0` lists a signed Feishu webhook with a mention and a Telegram webhook (channels detected from the URL) |
| `.env.example`, `demo/.env.example` | Every variable each stack.yml references (`keel-stack validate` checks this) |
| `probes:` in [`stack.yml`](stack.yml), [`checks/queue-depth.sh`](checks/queue-depth.sh) | One probe of every kind: an HTTP API call with assertions, TCP, DNS, TLS certificate, LLM health (`llm-anthropic`), and a script ([docs/probes.md](../../docs/probes.md)) |
| [`mappings/acme-billing.webhook.yml`](mappings/acme-billing.webhook.yml) | The team's own event source: any JSON webhook becomes an alert by adding a file, with no code |
| [`mappings/github-deployments.webhook.yml`](mappings/github-deployments.webhook.yml) | Optional: failed GitHub deployments (`deployment_status`), at `/ingest/github-deployments`. Off until listed in `hub.mappings` |

```bash
keel-stack init --example team --dir my-team                         # the same starter as stack.yml here (team template)
keel-stack validate --config examples/notification-hub/demo/stack.yml
keel-stack build --config examples/notification-hub/demo/stack.yml   # -> examples/notification-hub/demo/generated/hub/
# keel-stack generates configs only; mount / merge them into your already-deployed components:
# then reload and check by hand with the commands in generated/hub/RUNNING.md (docs/notification-hub-run.md)
```

CI builds both examples, for both deploy targets, and validates the output with `promtool`, `amtool` and `blackbox_exporter`. The checks are in `tests/upstream_validate.py` and `tests/test_hub.py`.
