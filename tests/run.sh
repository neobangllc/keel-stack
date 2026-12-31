#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "==> Running keel-stack automated test suite"

chmod +x bin/keel-stack install.sh tests/*.py tests/*.sh

# 1. Shell script syntax checks
echo "==> Shell syntax checks"
for f in bin/keel-stack install.sh tests/run.sh tests/install_upstream_tools.sh tests/hub_compose_e2e.sh examples/notification-hub/checks/*.sh; do bash -n "$f"; done
echo "  [PASS] bash -n on bin/keel-stack, install.sh and tests/*.sh"

# 2. Core: the CLI (init / validate / build, removed commands), stack.yml schema, alert-relay base endpoints
python3 tests/test_core.py




# 4. Notification hub: channel conformance, event mappings + relay hub endpoints, build generator
#    and the seam conformance cases (metric / event / email sources, alert engine API, deploy targets),
#    configurable probes (validation, build, keel-prober, LLM plugins)
python3 tests/test_channels.py
python3 tests/test_relay_hub.py
python3 tests/test_hub.py
python3 tests/test_probes.py

# 5. Validate generated hub configs with the real upstream binaries (promtool, amtool,
#    blackbox_exporter). Skips missing tools locally; CI sets KEEL_STACK_REQUIRE_UPSTREAM=1.
echo ""
echo "==> Validating generated configs with upstream binaries"
python3 tests/upstream_validate.py

# 6. Documentation linkcheck
echo ""
echo "==> Running markdown linkcheck"
python3 tests/linkcheck.py

echo ""
echo "ALL TESTS PASSED!"
