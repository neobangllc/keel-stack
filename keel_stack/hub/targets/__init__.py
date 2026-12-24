"""Deploy targets: the only layer where self-hosted and Grafana Cloud differ.
keel-stack generates configuration only; running the components is up to you
(docs/notification-hub-run.md).

Interface (keel_stack.hub.targets.base.Target):
  config_errors(hub)            -> [problems]
  relay_endpoint(hub)           -> (url Alertmanager calls, http_config)   # AM -> relay
  ingest_alertmanager_url(hub)  -> URL the relay POSTs ingested alerts to  # relay -> AM
  api(hub, env)                 -> engine API endpoints (doctor / verify / silence)
  render(hub, common)           -> target-specific files (scraper config)
  deploy(hub, out_dir, yes)     -> exit code (config sync only; never starts containers)
Both targets share every rule, Alertmanager route, mapping and relay setting.
"""
from __future__ import annotations

from .base import Target
from .grafana_cloud import GrafanaCloudTarget
from .self_hosted import SelfHostedTarget

TARGETS: dict[str, Target] = {}


def register_target(t: Target) -> Target:
    TARGETS[t.name] = t
    return t


for _t in (SelfHostedTarget(), GrafanaCloudTarget()):
    register_target(_t)
