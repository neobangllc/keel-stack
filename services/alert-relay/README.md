# keel-stack `alert-relay`

The notification hub's edge: a Python 3 standard-library HTTP service, published as `ghcr.io/neobangllc/keel-stack-relay:<version>` (public, amd64 and arm64). It reads the `relay/config.json` that `keel-stack build` generates (`ALERT_RELAY_CONFIG`, default `/etc/alert-relay/config.json`).

## Tokens (required)

The relay refuses to start unless both are set, and different:

| Variable | Sent by | Guards |
|---|---|---|
| `ALERT_RELAY_INGEST_TOKEN` | Alertmanager, the Cloudflare Email Worker, scheduled jobs | `POST /webhook/alertmanager`, `/webhook/grafana`, `/webhook/watchdog`; `GET\|POST /heartbeat/<name>`; `POST /ingest/*` for mappings without `verify` |
| `ALERT_RELAY_ADMIN_TOKEN` | Operators, Prometheus | `GET /metrics`, `GET /digest`, `POST /digest/flush`, `POST /-/reload`, `GET\|PUT /demo/metrics/<name>` (demo only) |

Send them as `Authorization: Bearer <token>`. Admin endpoints never accept `?token=`. `GET /healthz` and `/readyz` are public.

`POST /ingest/<name>` authenticates by the matched mapping:
- a mapping with `verify` (GitHub, Stripe, Sentry) accepts only a valid signature, and no token is needed. If its secret variable is empty, every event is rejected with 503 and the relay logs which variable to set; the startup log lists such mappings too;
- a mapping without `verify` needs the ingest token in the header. `?token=` works only when the mapping sets `accept_query_token: true`. Use that only for a sender that can neither set a header nor sign: the token ends up in its logs.

## Endpoints

- `POST /webhook/alertmanager`, `/webhook/grafana`: alert groups become cards on every webhook of their level (`notify.P0` / `P1`; P2 is buffered for the digest).
- `POST /webhook/watchdog`: the always-firing Watchdog alert, routed by Alertmanager. Its arrival is the only time the relay pings the external dead-man's switch (`DEADMAN_HEARTBEAT_URL`), at most once a minute. If Prometheus, Alertmanager or the relay stops, the pings stop and the switch alerts.
- `POST /ingest/<name>`, `/ingest/email`: provider events, mapped by `keel_stack/ingest.py` and posted to Alertmanager `/api/v2/alerts`.
- `GET|POST /heartbeat/<name>`: a scheduled job's check-in, exported as `keel_heartbeat_last_seen_timestamp_seconds`.
- `GET /digest`, `POST /digest/flush`: show or send the P2 digest now. Times on cards use `hub.timezone`.
- `POST /-/reload`: re-reads the config file and swaps it in atomically (a request sees either the old or the new config), then restarts the digest and IMAP workers to match it.
- `GET /metrics`: delivery, channel, ingest, dead-man and heartbeat metrics.

## Delivery

Channels, payloads, receipts, retries and fallback live in [`keel_stack/notify.py`](../../keel_stack/notify.py), copied into the image as `keel_notify.py`. A `notify` entry without `channel` is resolved from its URL at send time: Feishu, Slack, Discord, Telegram, otherwise a generic JSON webhook. External text (labels, annotations) is escaped by each channel, so it cannot mention everyone or add links. Buttons accept https URLs only, and outbound requests never follow redirects.

Request bodies are capped at `ALERT_RELAY_MAX_BODY_BYTES` (default 1 MiB, `413` beyond). A malformed `Content-Length`, a non-UTF-8 body or invalid JSON returns `400`. The access log redacts `token=`.
