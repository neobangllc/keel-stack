"""Pinned images for running the generated configs (docs/notification-hub-run.md).

keel-stack does not start containers; these are the versions the generated configs
are validated against (tests/install_upstream_tools.sh pins the same tool versions) and
the versions the test-only tests/e2e/docker-compose.yml runs. tests/test_hub.py keeps the
three in lockstep.
"""
from __future__ import annotations

from .. import __version__

RELAY_REPO = "ghcr.io/neobangllc/keel-stack-relay"     # public package
PROBER_REPO = "ghcr.io/neobangllc/keel-stack-prober"   # script and plugin probes (services/prober)

IMAGES: dict[str, str] = {
    "prometheus": "prom/prometheus:v2.55.1",
    "alertmanager": "prom/alertmanager:v0.27.0",
    "blackbox": "prom/blackbox-exporter:v0.30.0",
    "json_exporter": "prometheuscommunity/json-exporter:v0.7.0",
    "alloy": "grafana/alloy:v1.5.1",
    "relay": f"{RELAY_REPO}:{__version__}",
    "prober": f"{PROBER_REPO}:{__version__}",
}
