"""Python (FastAPI / ASGI) SaaS starter for keel-stack.

Compliant with keel `docker-service` + `observability` contracts:
- OTel OTLP/HTTP tracing & metrics (with low-cardinality Contract A HTTP metrics)
- Structured JSON logs automatically injecting `trace_id` & `span_id`
- `X-Trace-Id` response header middleware
- `/healthz` and `/readyz` endpoints
- Safe `attach_tenant_context` helper (writes `tenant_id` ONLY to Trace/Log/Error tags)
- GlitchTip / Sentry SDK initialization via `SENTRY_DSN`
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

try:
    import sentry_sdk
except ImportError:  # pragma: no cover
    sentry_sdk = None  # type: ignore[assignment]

SERVICE_NAME = os.environ.get("OTEL_SERVICE_NAME", "my-saas-python-api")
READY = True


class JsonTraceFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        span = trace.get_current_span()
        ctx = span.get_span_context() if span else None
        payload: dict[str, Any] = {
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(record.created)),
            "level": record.levelname,
            "service": SERVICE_NAME,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if ctx and ctx.is_valid:
            payload["trace_id"] = format(ctx.trace_id, "032x")
            payload["span_id"] = format(ctx.span_id, "016x")
        tenant_id = getattr(record, "tenant_id", None)
        if tenant_id:
            payload["tenant_id"] = tenant_id
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> logging.Logger:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonTraceFormatter())
    root = logging.getLogger(SERVICE_NAME)
    root.setLevel(logging.INFO)
    root.handlers = [handler]
    return root


def init_observability() -> tuple[trace.Tracer, metrics.Meter]:
    resource = Resource.create({"service.name": SERVICE_NAME})

    tp = TracerProvider(resource=resource)
    tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(tp)

    reader = PeriodicExportingMetricReader(OTLPMetricExporter(), export_interval_millis=15000)
    mp = MeterProvider(resource=resource, metric_readers=[reader])
    metrics.set_meter_provider(mp)

    sentry_dsn = os.environ.get("SENTRY_DSN", "").strip()
    if sentry_dsn and sentry_sdk is not None:
        sentry_sdk.init(
            dsn=sentry_dsn,
            traces_sample_rate=0.0,  # Traces go to OTel Collector -> Tempo
            send_default_pii=False,
        )

    return trace.get_tracer(SERVICE_NAME), metrics.get_meter(SERVICE_NAME)


def attach_tenant_context(tenant_id: str) -> None:
    """Attach high-cardinality tenant_id ONLY to Traces and Error Tags (never Metrics)."""
    if not tenant_id:
        return
    span = trace.get_current_span()
    if span and span.get_span_context().is_valid:
        span.set_attribute("tenant_id", tenant_id)
    if sentry_sdk is not None:
        sentry_sdk.set_tag("tenant_id", tenant_id)


logger = configure_logging()
tracer, meter = init_observability()

# Contract A metrics: low-cardinality labels ONLY (`service`, `method`, `route`, `status`)
http_requests_total = meter.create_counter("http_server_requests_total")
http_request_duration_seconds = meter.create_histogram("http_server_request_duration_seconds", unit="s")

app = FastAPI(title=SERVICE_NAME)


@app.middleware("http")
async def observability_middleware(request: Request, call_next: Any) -> Response:
    start = time.perf_counter()
    route_path = request.url.path
    with tracer.start_as_current_span(f"{request.method} {route_path}") as span:
        response: Response = await call_next(request)
        elapsed = time.perf_counter() - start
        span.set_attribute("http.response.status_code", response.status_code)

        ctx = span.get_span_context()
        if ctx.is_valid:
            response.headers["X-Trace-Id"] = format(ctx.trace_id, "032x")

        attrs = {
            "service": SERVICE_NAME,
            "method": request.method,
            "route": route_path,
            "status": str(response.status_code),
        }
        http_requests_total.add(1, attrs)
        http_request_duration_seconds.record(elapsed, attrs)
        return response


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok", "service": SERVICE_NAME}


@app.get("/readyz")
async def readyz() -> Response:
    if not READY:
        return JSONResponse({"status": "not_ready"}, status_code=503)
    return JSONResponse({"status": "ready", "service": SERVICE_NAME}, status_code=200)


@app.get("/api/v1/orders")
async def list_orders(request: Request) -> dict[str, Any]:
    tenant_id = request.headers.get("X-Tenant-Id", "")
    attach_tenant_context(tenant_id)
    logger.info("listing orders", extra={"tenant_id": tenant_id})
    return {"orders": [], "service": SERVICE_NAME}
