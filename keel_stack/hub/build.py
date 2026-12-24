"""`keel-stack build`: stack.yml -> generated/hub/ (deterministic; never holds a credential).

Only native component configs are generated (Prometheus, Alertmanager, exporters, alert-relay,
Alloy for grafana-cloud). keel-stack does not generate Compose files or start containers."""
from __future__ import annotations

import pathlib
from typing import Any

from .model import Hub, load_hub
from .render import render_common, render_running_notes
from .targets import TARGETS


def build_files(raw: dict[str, Any], base_dir: pathlib.Path) -> tuple[Hub, dict[str, str]]:
    hub = load_hub(raw, base_dir)
    if hub.errors:
        return hub, {}
    target = TARGETS[hub.target]
    relay_url, http_config = target.relay_endpoint(hub)
    common = render_common(hub, relay_url, http_config, target.ingest_alertmanager_url(hub))
    files = dict(common.files)
    files.update(target.render(hub, common))
    files["RUNNING.md"] = render_running_notes(hub, common, target.components(hub), target.manual_steps(hub))
    return hub, files
