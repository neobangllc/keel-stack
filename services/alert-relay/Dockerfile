FROM python:3.12-alpine AS runtime

RUN addgroup -S relay && adduser -S -G relay relay

WORKDIR /app
# Build context is rendered by `keel-stack sync` (generated/alert-relay-src/), which
# copies keel_stack/notify.py here as keel_notify.py.
COPY app.py keel_notify.py /app/

RUN chown -R relay:relay /app

USER relay

EXPOSE 9095

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9095/healthz', timeout=3)"

CMD ["python3", "/app/app.py"]
