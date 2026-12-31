# Published keel-prober image: ghcr.io/neobangllc/keel-stack-prober:<version> (linux/amd64, linux/arm64).
# Built by .github/workflows/release-image.yml from the repository root:
#   docker build -f services/prober/Dockerfile -t keel-stack-prober:dev .
# Runs the script and plugin probes of `keel-stack build` (generated/hub/prober/config.json, mounted at
# /etc/keel-prober/config.json) and exports the results on :9116/metrics. Mount the directory that holds
# stack.yml at /etc/keel-prober/stack (read-only): script probes and team plugins are read from there.
# Refuses to start without KEEL_PROBER_TOKEN. bash, curl and jq are included for scripts.
# The base image is pinned by digest; Dependabot (.github/dependabot.yml) proposes updates.
FROM python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc

ARG VERSION=dev
LABEL org.opencontainers.image.source="https://github.com/neobangllc/keel-stack" \
      org.opencontainers.image.title="keel-stack-prober" \
      org.opencontainers.image.description="keel-stack probe runner: script and plugin probes (LLM health, ...) as Prometheus metrics" \
      org.opencontainers.image.version="${VERSION}"

RUN apk add --no-cache bash curl jq tzdata ca-certificates \
    && addgroup -S prober && adduser -S -G prober prober \
    && mkdir -p /etc/keel-prober/stack

WORKDIR /app
COPY services/prober/app.py /app/app.py
COPY keel_stack/hub/plugins /app/plugins

ENV KEEL_PROBER_CONFIG=/etc/keel-prober/config.json \
    KEEL_PROBER_PORT=9116

USER prober
EXPOSE 9116

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9116/healthz', timeout=3)"

CMD ["python3", "/app/app.py"]
