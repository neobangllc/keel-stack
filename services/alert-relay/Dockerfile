FROM python:3.12-alpine AS runtime

RUN addgroup -S relay && adduser -S -G relay relay

WORKDIR /app
# Build context is rendered by `keel-stack sync` (generated/alert-relay-src/), which
# copies keel_stack/notify.py here as keel_notify.py.
RUN apk add --no-cache tzdata && mkdir -p /var/lib/alert-relay && chown relay:relay /var/lib/alert-relay

WORKDIR /app
# keel_ingest.py (keel_stack/ingest.py) maps provider events to Alertmanager alerts.
COPY app.py keel_notify.py keel_ingest.py /app/

RUN chown -R relay:relay /app

USER relay

EXPOSE 9095

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9095/healthz', timeout=3)"

CMD ["python3", "/app/app.py"]
