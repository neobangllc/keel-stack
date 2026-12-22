# Go SaaS Starter for `keel-stack`

Drop-in Go reference template compliant with `keel` (`docker-service` + `observability` presets) and `keel-stack`.

## Included
- OpenTelemetry OTLP/HTTP trace & metric exporters (`OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`)
- `slog` JSON logging handler automatically injecting `trace_id` & `span_id`
- `X-Trace-Id` HTTP response header middleware
- `/healthz` (liveness) & `/readyz` (readiness, flips false on `SIGTERM`)
- `RecordTenantContext` helper: attaches `tenant_id` **only** to Trace Span Attributes & Log fields (never Metric labels)
- Low-cardinality `http_server_requests_total` & `http_server_request_duration_seconds` metrics matching `keel` Contract A rules
- Multi-stage, non-root `Dockerfile` with real `HEALTHCHECK`

## Run
```bash
export OTEL_SERVICE_NAME=my-saas-go-api
export OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318
go mod tidy && go run .
```
