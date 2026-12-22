# keel-stack `alert-relay`

Lightweight Python 3 standard-library alert router and reliable notification relay.

## Endpoints

- `POST /webhook/alertmanager` — Alertmanager v4 webhook receiver
- `POST /webhook/grafana` — Grafana Unified Alerting webhook receiver
- `POST /webhook/sentry` — Sentry issue alerts (legacy WebHooks plugin payload), turned into a notify card with a **Sentry Issue** button. `keel-stack setup sentry-feishu` points Sentry here. Level `fatal` → P0, `error` → P1, others → P2.
- `GET /verify/sentry/<event_id>` — whether a Sentry event reached the relay and was delivered (used by `keel-stack verify`)
- `GET /healthz` / `GET /readyz` — Liveness & Dead-Man's-Switch probe endpoint (for `keel` `probes.yml`)
- `GET /metrics` — Prometheus/VictoriaMetrics metrics (`keel_alert_relay_deliveries_total`, `keel_alert_relay_up`)

## Features

- Tiered routing (`P0` -> `p0_prod`, `P1` -> `p1_ops`, or explicit `route` label)
- Enriches alert cards with clickable 5-minute time-window deep links to **Grafana**, **Loki**, **Tempo**, and **Runbook**
- Strict Feishu receipt verification (`code == 0` / `StatusCode == 0`), optional HMAC-SHA256 signing (`FEISHU_SIGN_SECRET`), exponential backoff retries, and `ALERT_WEBHOOK_FALLBACK` failover
- Optional outbound Dead-Man's-Switch heartbeat pings (`DEADMAN_HEARTBEAT_URL`)
- Request bodies are capped at `ALERT_RELAY_MAX_BODY_BYTES` (default 1 MiB, returns `413` when exceeded). A malformed `Content-Length`, a non-UTF-8 body or invalid JSON returns `400`.
- Optional webhook shared secret: when `ALERT_RELAY_WEBHOOK_TOKEN` is set, `POST /webhook/*` and `GET /verify/*` require `Authorization: Bearer <token>` or `?token=<token>` (for senders such as Sentry that cannot set headers), and return `401` otherwise. The access log redacts `token=`. It is off by default. The generated Alertmanager and Grafana contact points do not send this header yet, so only enable it for a relay that external senders reach directly (for example through a Compose override), not for the built-in alerting path.

## Shared notifier

Payload building (Feishu / Slack / PagerDuty / generic webhook), receipt validation (Feishu `code==0`, Slack `ok`, PagerDuty `status==success`), retries and fallback are implemented once, in [`keel_stack/notify.py`](../../keel_stack/notify.py). `keel-stack notify-test` and this relay both use that module. `keel-stack sync` renders the image build context into `generated/alert-relay-src/` (`Dockerfile`, `app.py`, and `notify.py` copied as `keel_notify.py`), so build the image from there rather than from this directory.
