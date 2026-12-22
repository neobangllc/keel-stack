"""Provider plugin interface for `keel-stack plan` / `apply`.

A provider plugin does three things, with no state file:

1. read():   fetch the provider's current state through its API;
2. diff():   compare it with what the YAML declares and return Changes;
3. apply():  carry out one Change.

Every run reads the provider again, so the YAML plus the provider's own data is
the whole truth. Resources keel-stack creates carry a managed-by marker (a
name prefix, a tag or a description, whatever the provider supports). Only
those are ever updated or deleted; resources made by hand are read, counted
and left alone. Deleting needs an explicit --prune.
"""
from __future__ import annotations

import pathlib
from dataclasses import dataclass, field
from typing import Any, Callable

from .. import credentials as creds

MANAGED_PREFIX = "keel-stack: "

# Change actions, in display order.
ACTIONS = ("create", "update", "delete", "orphan", "blocked", "unknown", "manual", "error", "ok")
ACTION_LABEL = {
    "create": "+ 新建",
    "update": "~ 修改",
    "delete": "- 删除",
    "orphan": "🗑 不再声明",
    "blocked": "⛔ 无法确认",
    "unknown": "❔ 待核实",
    "manual": "👀 需人工",
    "error": "❌ 出错",
    "ok": "✓ 已就绪",
}
# Actions that change the provider (what `apply` executes).
WRITE_ACTIONS = ("create", "update", "delete")


class Blocked(Exception):
    """The provider cannot be read: credentials or settings are missing."""

    def __init__(self, missing: list[str]) -> None:
        super().__init__(", ".join(missing))
        self.missing = missing


@dataclass
class Change:
    provider: str
    action: str
    resource: str
    detail: str = ""
    services: list[str] = field(default_factory=list)
    run: Callable[[], Any] | None = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {"provider": self.provider, "action": self.action, "resource": self.resource, "detail": self.detail, "services": self.services}


@dataclass
class Context:
    eff: dict[str, Any]
    base_dir: pathlib.Path
    services: list[dict[str, Any]]  # resolved health contracts (health.model.load_service_health)
    prune: bool = False

    @property
    def creds(self) -> creds.Credentials:
        return creds.current()


class Provider:
    """Base class. Subclasses set `name` / `title` and implement read / diff (and preview)."""

    name = ""
    title = ""

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx

    def services(self) -> list[dict[str, Any]]:
        """Services this provider is responsible for."""
        raise NotImplementedError

    def read(self) -> Any:
        raise NotImplementedError

    def diff(self, state: Any) -> list[Change]:
        raise NotImplementedError

    def preview(self) -> list[Change]:
        """What would be checked when read() is blocked (no credentials)."""
        return []

    def apply(self, change: Change) -> None:
        if change.run is None:
            raise RuntimeError(f"{self.name}: nothing to execute for {change.resource}")
        change.run()

    def change(self, action: str, resource: str, detail: str = "", services: list[str] | None = None, run: Callable[[], Any] | None = None) -> Change:
        return Change(self.name, action, resource, detail, list(services or []), run)
