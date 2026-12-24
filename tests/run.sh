#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

echo "==> Running keel-stack automated test suite"

# Ensure executables have +x
chmod +x bin/keel-stack install.sh tests/run.sh tests/test_suite.py tests/test_health.py tests/test_doctor.py tests/test_verify.py tests/test_plan.py tests/test_plan_betterstack.py tests/test_hosted.py tests/test_keel_e2e.py tests/test_channels.py tests/test_relay_hub.py tests/test_hub.py tests/linkcheck.py tests/upstream_validate.py tests/install_upstream_tools.sh

# 1. Shell script syntax checks
echo "==> Shell syntax checks"
bash -n bin/keel-stack
bash -n install.sh
bash -n tests/run.sh
bash -n tests/install_upstream_tools.sh
bash -n tests/hub_compose_e2e.sh
echo "  [PASS] bash -n on bin/keel-stack, install.sh, tests/run.sh, tests/install_upstream_tools.sh"

# 2. Run main Python test suite (schema, multi-provider rendering, real docker compose config,
#    CLI lifecycle, Contracts A/B/C, live HTTP mock alert-relay & notify-test, guardrails, starters)
python3 tests/test_suite.py

# 2b. Service health contract / engine tests
python3 tests/test_health.py

# 2c. Health checkup (doctor) against mocked provider APIs
python3 tests/test_doctor.py

# 2d. End-to-end verify + alert-relay Sentry path against mocked providers
python3 tests/test_verify.py

# 2e. plan / apply (provider plugins; setup sentry-feishu is an alias) against mocked providers
python3 tests/test_plan.py
python3 tests/test_plan_betterstack.py

# 2f. Hosted-only mode, relay token in Compose, relay Sentry routing
python3 tests/test_hosted.py

# 2g. examples/keel-e2e: keel-generated health.yml -> plan -> apply -> doctor (L3) -> verify, mocked providers
python3 tests/test_keel_e2e.py

# 2h. Notification hub: channel conformance (every registered channel), event-mapping
#     conformance, alert-relay ingest / digest / heartbeat / watchdog endpoints
python3 tests/test_channels.py
python3 tests/test_relay_hub.py

# 2i. Notification hub build generator, model validation, and the seam conformance cases
#     (metric / event / email sources, alert engine API, deploy targets)
python3 tests/test_hub.py

# 3. Run root stack.yml sync + check (and clean up generated/ afterward if untracked)
echo ""
echo "==> Verifying root stack.yml end-to-end"
./bin/keel-stack sync
./bin/keel-stack check --strict
./bin/keel-stack status --json >/dev/null
echo "  [PASS] root stack.yml sync + check --strict + status --json"

# 4. Validate rendered configs with real upstream binaries (promtool, amtool,
#    blackbox_exporter, otelcol-contrib). Skips missing tools locally; CI sets
#    KEEL_STACK_REQUIRE_UPSTREAM=1 after running tests/install_upstream_tools.sh.
echo ""
echo "==> Validating rendered configs with upstream binaries"
python3 tests/upstream_validate.py

# 5. Run documentation linkcheck
echo ""
echo "==> Running markdown linkcheck"
python3 tests/linkcheck.py

echo ""
echo "ALL TESTS PASSED!"
