#!/usr/bin/env bash
# Download pinned upstream binaries used by tests/upstream_validate.py to check
# rendered configs with the same versions as the images in generated Compose.
# Versions MUST match the image tags in keel_stack/ (upstream_validate.py
# fails on mismatch). Usage: tests/install_upstream_tools.sh <dest-bin-dir>
set -euo pipefail

DEST="${1:?usage: install_upstream_tools.sh <dest-bin-dir>}"
PROMETHEUS_VERSION="2.55.1"     # prom/prometheus:v2.55.1
ALERTMANAGER_VERSION="0.27.0"   # prom/alertmanager:v0.27.0
BLACKBOX_VERSION="0.25.0"       # prom/blackbox-exporter:v0.25.0
OTELCOL_VERSION="0.114.0"       # otel/opentelemetry-collector-contrib:0.114.0

case "$(uname -s)-$(uname -m)" in
  Linux-x86_64) OS=linux; ARCH=amd64 ;;
  Linux-aarch64) OS=linux; ARCH=arm64 ;;
  Darwin-x86_64) OS=darwin; ARCH=amd64 ;;
  Darwin-arm64) OS=darwin; ARCH=arm64 ;;
  *) echo "unsupported platform: $(uname -s)-$(uname -m)" >&2; exit 1 ;;
esac

mkdir -p "$DEST"
DEST="$(cd "$DEST" && pwd)"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

sha256() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'; else shasum -a 256 "$1" | awk '{print $1}'; fi
}

# fetch <base-url> <tarball> <checksums-file> <member-path-in-tarball>...
fetch() {
  local base="$1" tarball="$2" sums="$3"
  shift 3
  curl -fsSL --retry 3 -o "$WORK/$tarball" "$base/$tarball"
  curl -fsSL --retry 3 -o "$WORK/$tarball.sums" "$base/$sums"
  local want got
  want="$(awk -v f="$tarball" '$2 == f {print $1}' "$WORK/$tarball.sums")"
  got="$(sha256 "$WORK/$tarball")"
  if [[ -z "$want" || "$want" != "$got" ]]; then
    echo "checksum mismatch for $tarball (want=${want:-missing} got=$got)" >&2
    exit 1
  fi
  tar -xzf "$WORK/$tarball" -C "$WORK" "$@"
  local member
  for member in "$@"; do
    install -m 0755 "$WORK/$member" "$DEST/$(basename "$member")"
  done
}

fetch "https://github.com/prometheus/prometheus/releases/download/v${PROMETHEUS_VERSION}" \
  "prometheus-${PROMETHEUS_VERSION}.${OS}-${ARCH}.tar.gz" sha256sums.txt \
  "prometheus-${PROMETHEUS_VERSION}.${OS}-${ARCH}/promtool"
fetch "https://github.com/prometheus/alertmanager/releases/download/v${ALERTMANAGER_VERSION}" \
  "alertmanager-${ALERTMANAGER_VERSION}.${OS}-${ARCH}.tar.gz" sha256sums.txt \
  "alertmanager-${ALERTMANAGER_VERSION}.${OS}-${ARCH}/amtool"
fetch "https://github.com/prometheus/blackbox_exporter/releases/download/v${BLACKBOX_VERSION}" \
  "blackbox_exporter-${BLACKBOX_VERSION}.${OS}-${ARCH}.tar.gz" sha256sums.txt \
  "blackbox_exporter-${BLACKBOX_VERSION}.${OS}-${ARCH}/blackbox_exporter"
fetch "https://github.com/open-telemetry/opentelemetry-collector-releases/releases/download/v${OTELCOL_VERSION}" \
  "otelcol-contrib_${OTELCOL_VERSION}_${OS}_${ARCH}.tar.gz" opentelemetry-collector-releases_otelcol-contrib_checksums.txt \
  otelcol-contrib

echo "installed promtool, amtool, blackbox_exporter, otelcol-contrib into $DEST"
