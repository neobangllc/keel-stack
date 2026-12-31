#!/usr/bin/env bash
# Cross-platform Linux/macOS installer for keel-stack.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/neobangllc/keel-stack/main/install.sh | bash
# Or from a local checkout:
#   ./install.sh [--dir /path/to/install] [--bin-dir ~/.local/bin]
set -euo pipefail

REPO_URL="${KEEL_STACK_REPO:-https://github.com/neobangllc/keel-stack.git}"
REF="${KEEL_STACK_REF:-main}"
INSTALL_DIR="${KEEL_STACK_HOME:-$HOME/.keel-stack}"
BIN_DIR="${KEEL_STACK_BIN_DIR:-$HOME/.local/bin}"

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) INSTALL_DIR="$2"; shift 2 ;;
    --bin-dir) BIN_DIR="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    -h|--help)
      cat <<EOF
Usage: install.sh [--dir <install-dir>] [--bin-dir <bin-dir>] [--ref <git-ref>]

Installs keel-stack CLI into <bin-dir>/keel-stack (default: ~/.local/bin/keel-stack).
Requires Python 3.10+ (with PyYAML or uv) and Docker Compose v2+.
EOF
      exit 0
      ;;
    *)
      echo "error: unknown option: $1" >&2
      exit 1
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || true)"

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 is required" >&2
  exit 1
fi

if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/bin/keel-stack" ] && [ -d "$SCRIPT_DIR/keel_stack" ]; then
  SOURCE_DIR="$SCRIPT_DIR"
  echo "Installing keel-stack from local checkout: $SOURCE_DIR"
else
  if ! command -v git >/dev/null 2>&1; then
    echo "error: git is required for remote installation" >&2
    exit 1
  fi
  mkdir -p "$(dirname "$INSTALL_DIR")"
  if [ -d "$INSTALL_DIR/.git" ]; then
    echo "Updating existing keel-stack in $INSTALL_DIR ($REF)..."
    git -C "$INSTALL_DIR" fetch --depth 1 origin "$REF"
    git -C "$INSTALL_DIR" checkout -q FETCH_HEAD
  else
    echo "Cloning keel-stack ($REF) into $INSTALL_DIR..."
    git clone --depth 1 --branch "$REF" "$REPO_URL" "$INSTALL_DIR"
  fi
  SOURCE_DIR="$INSTALL_DIR"
fi

chmod +x "$SOURCE_DIR/bin/keel-stack"
mkdir -p "$BIN_DIR"
ln -sf "$SOURCE_DIR/bin/keel-stack" "$BIN_DIR/keel-stack"

echo "Installed: $BIN_DIR/keel-stack -> $SOURCE_DIR/bin/keel-stack"
if ! printf '%s' ":$PATH:" | grep -q ":$BIN_DIR:"; then
  echo "Note: add '$BIN_DIR' to your PATH (e.g. export PATH=\"$BIN_DIR:\$PATH\")."
fi
echo "Next steps: keel-stack init --preset full-oss && keel-stack check"
