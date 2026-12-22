import http from "node:http";
import { metrics, trace } from "@opentelemetry/api";
import * as Sentry from "@sentry/node";
import pino from "pino";

const serviceName = process.env.OTEL_SERVICE_NAME || "my-saas-node-api";
const port = Number(process.env.PORT || "3000");
let isReady = true;

// Structured JSON logger automatically injecting trace_id & span_id
const logger = pino({
  base: { service: serviceName },
  mixin() {
    const span = trace.getActiveSpan();
    if (!span) return {};
    const ctx = span.spanContext();
    return { trace_id: ctx.traceId, span_id: ctx.spanId };
  },
});

const tracer = trace.getTracer(serviceName);
const meter = metrics.getMeter(serviceName);

// Contract A metrics: low-cardinality labels ONLY (`service`, `method`, `route`, `status`)
const httpRequestsTotal = meter.createCounter("http_server_requests_total");
const httpDurationSeconds = meter.createHistogram("http_server_request_duration_seconds", {
  unit: "s",
});

/**
 * Attach high-cardinality tenant_id ONLY to Trace Span Attributes, Logs, and Error Tags
 * — NEVER to Metric labels (keel observability contract).
 */
export function recordTenantContext(tenantId: string | undefined): pino.Logger {
  if (!tenantId) return logger;
  const span = trace.getActiveSpan();
  if (span) {
    span.setAttribute("tenant_id", tenantId);
  }
  Sentry.setTag("tenant_id", tenantId);
  return logger.child({ tenant_id: tenantId });
}

const server = http.createServer((req, res) => {
  const startNs = process.hrtime.bigint();
  const method = req.method || "GET";
  const pathname = new URL(req.url || "/", "http://localhost").pathname;

  tracer.startActiveSpan(`${method} ${pathname}`, (span) => {
    const ctx = span.spanContext();
    if (ctx.traceId) {
      res.setHeader("X-Trace-Id", ctx.traceId);
    }

    res.on("finish", () => {
      const elapsedSec = Number(process.hrtime.bigint() - startNs) / 1e9;
      span.setAttribute("http.response.status_code", res.statusCode);
      const attrs = {
        service: serviceName,
        method,
        route: pathname,
        status: String(res.statusCode),
      };
      httpRequestsTotal.add(1, attrs);
      httpDurationSeconds.record(elapsedSec, attrs);
      span.end();
    });

    if (pathname === "/healthz") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "ok", service: serviceName }));
      return;
    }

    if (pathname === "/readyz") {
      if (!isReady) {
        res.writeHead(503, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ status: "not_ready" }));
        return;
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "ready", service: serviceName }));
      return;
    }

    if (pathname === "/api/v1/orders") {
      const tenantId = typeof req.headers["x-tenant-id"] === "string" ? req.headers["x-tenant-id"] : undefined;
      const reqLog = recordTenantContext(tenantId);
      reqLog.info("listing orders");
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ orders: [], service: serviceName }));
      return;
    }

    res.writeHead(404, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: "not_found" }));
  });
});

process.on("SIGTERM", () => {
  isReady = false;
  server.close();
});

server.listen(port, () => {
  logger.info({ port }, "server listening");
});
