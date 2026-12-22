#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "==> Running keel-stack automated test suite"

# Ensure executables have +x
chmod +x bin/keel-stack install.sh tests/run.sh tests/test_suite.py tests/linkcheck.py

# 1. Shell script syntax checks
echo "==> Shell syntax checks"
bash -n bin/keel-stack
bash -n install.sh
bash -n tests/run.sh
echo "  [PASS] bash -n on bin/keel-stack, install.sh, tests/run.sh"

# 2. Run main Python test suite (schema, multi-provider rendering, real docker compose config,
#    CLI lifecycle, Contracts A/B/C, live HTTP mock alert-relay & notify-test, guardrails, starters)
python3 tests/test_suite.py

# 3. Run root stack.yml sync + check (and clean up generated/ afterward if untracked)
echo ""
echo "==> Verifying root stack.yml end-to-end"
./bin/keel-stack sync
./bin/keel-stack check --strict
./bin/keel-stack status --json >/dev/null
echo "  [PASS] root stack.yml sync + check --strict + status --json"

# 4. Run documentation linkcheck
echo ""
echo "==> Running markdown linkcheck"
python3 tests/linkcheck.py

echo ""
echo "ALL TESTS PASSED!"
