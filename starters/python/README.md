# Python (FastAPI / ASGI) SaaS Starter for `keel-stack`

Drop-in FastAPI reference template compliant with `keel` (`docker-service` + `observability` presets) and `keel-stack`.

## Included
- OpenTelemetry OTLP/HTTP trace & metric exporters (`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`)
- Structured JSON logger injecting `trace_id` & `span_id`
- `X-Trace-Id` response header middleware
- `/healthz` & `/readyz` endpoints
- Safe `attach_tenant_context` helper (`tenant_id` goes only to Trace Attributes / Log Fields / Error Tags)
- GlitchTip / Sentry SDK initialization (`SENTRY_DSN`, with `send_default_pii=False`)
- Multi-stage, non-root `Dockerfile` with real `HEALTHCHECK`

## Run
```bash
export OTEL_SERVICE_NAME=my-saas-python-api
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
uvicorn app:app --host 0.0.0.0 --port 8000
```
