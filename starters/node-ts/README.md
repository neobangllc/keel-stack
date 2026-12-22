# Node.js / TypeScript SaaS Starter for `keel-stack`

Drop-in TypeScript reference template compliant with `keel` (`docker-service` + `observability` presets) and `keel-stack`.

## Included
- OpenTelemetry Node SDK (`src/instrumentation.ts`) + GlitchTip / Sentry initialization (`SENTRY_DSN`)
- `pino` JSON logger automatically injecting `trace_id` & `span_id`
- `X-Trace-Id` HTTP response header middleware
- `/healthz` & `/readyz` endpoints
- Safe `recordTenantContext` helper (`tenant_id` only on Trace Attributes, Logs, and Sentry Tags — never Metrics)
- Multi-stage, non-root `Dockerfile` with real `HEALTHCHECK`

## Frontend SourceMap Security (`keel` Observability Contract)
If you ship a web frontend alongside your Node service:
1. Build with hidden source maps (e.g. Vite `build: { sourcemap: 'hidden' }`).
2. Upload `.map` files privately to GlitchTip / Sentry during CI release (`sentry-cli sourcemaps upload`).
3. **Strip `.map` files from the public Docker image / CDN artifact** before serving (`find dist -name '*.map' -delete`) so source code is never exposed publicly.
