"""Deploy targets: the only layer where self-hosted and Grafana Cloud differ.

Interface (keel_stack.hub.targets.base.Target):
  config_errors(hub)            -> [problems]
  relay_endpoint(hub)           -> (url Alertmanager calls, http_config)   # AM -> relay
  ingest_alertmanager_url(hub)  -> URL the relay POSTs ingested alerts to  # relay -> AM
  render(hub, common)           -> extra files (scraper config, Compose, README)
  deploy(hub, out_dir, yes)     -> exit code
Both targets share every rule, Alertmanager route, mapping and relay setting.
"""
from __future__ import annotations

from .base import Target
from .compose import ComposeTarget
from .grafana_cloud import GrafanaCloudTarget

TARGETS: dict[str, Target] = {}


def register_target(t: Target) -> Target:
    TARGETS[t.name] = t
    return t


for _t in (ComposeTarget(), GrafanaCloudTarget()):
    register_target(_t)
