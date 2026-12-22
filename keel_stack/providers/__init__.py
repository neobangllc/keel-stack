"""Provider plugins for `keel-stack plan` / `apply` (see base.py for the interface)."""
from __future__ import annotations

from .base import ACTION_LABEL, ACTIONS, WRITE_ACTIONS, Blocked, Change, Context, Provider
from .betterstack import BetterStackProvider
from .feishu import FeishuProvider
from .sentry import SentryProvider

# Order matters: apply runs providers in this order.
REGISTRY: dict[str, type[Provider]] = {
    SentryProvider.name: SentryProvider,
    BetterStackProvider.name: BetterStackProvider,
    FeishuProvider.name: FeishuProvider,
}

__all__ = ["ACTIONS", "ACTION_LABEL", "WRITE_ACTIONS", "REGISTRY", "Blocked", "Change", "Context", "Provider"]
