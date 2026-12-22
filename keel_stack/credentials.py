"""Credential references: `${VAR}` in stack.yml, values from the environment or `.env`.

stack.yml never holds a secret. Its optional `credentials:` block only says which
environment variable carries each credential:

    credentials:
      sentry:      { token: ${SENTRY_AUTH_TOKEN}, org: ${SENTRY_ORG} }
      betterstack: { token: ${BETTERSTACK_API_TOKEN} }

Every key has a default variable (DEFAULT_REFS), so the block is only needed to
rename one. Values are looked up in the process environment first, then in
`.env` next to stack.yml. A reference may carry a default: `${SENTRY_URL:-https://sentry.io}`.

Commands that talk to providers call `activate(eff, base_dir)` once; the vendor
clients then read credentials through `lookup()` / `env_value()`. Without
activation they read the plain process environment (as in v0.2).
"""
from __future__ import annotations

import os
import pathlib
import re
from typing import Any

from .config import load_dotenv

REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}$")

# (provider, key) -> default environment variable
DEFAULT_REFS: dict[tuple[str, str], str] = {
    ("sentry", "token"): "SENTRY_AUTH_TOKEN",
    ("sentry", "org"): "SENTRY_ORG",
    ("sentry", "url"): "SENTRY_URL",
    ("sentry", "team"): "SENTRY_TEAM",
    ("sentry", "dsn"): "SENTRY_DSN",
    ("betterstack", "token"): "BETTERSTACK_API_TOKEN",
    ("betterstack", "url"): "BETTERSTACK_API_URL",
    ("feishu", "sign_secret"): "FEISHU_SIGN_SECRET",
    ("relay", "token"): "ALERT_RELAY_WEBHOOK_TOKEN",
}


def parse_ref(value: str) -> tuple[str, str | None]:
    """('VAR', default or None) for a `${VAR}` / `${VAR:-default}` reference."""
    m = REF_RE.match(str(value).strip())
    if not m:
        raise ValueError(f"credential must be a ${{VAR}} reference, got {value!r}")
    return m.group(1), m.group(2)


class Credentials:
    def __init__(self, eff: dict[str, Any] | None = None, base_dir: pathlib.Path | None = None) -> None:
        self.refs: dict[tuple[str, str], tuple[str, str | None]] = {k: (v, None) for k, v in DEFAULT_REFS.items()}
        for provider, keys in ((eff or {}).get("credentials") or {}).items():
            for key, ref in (keys or {}).items():
                self.refs[(str(provider), str(key))] = parse_ref(str(ref))
        self.dotenv = load_dotenv(base_dir / ".env") if base_dir else {}

    def env_value(self, var: str) -> str:
        """A variable from the process environment, else from .env (empty when unset)."""
        val = os.environ.get(var, "").strip()
        return val or self.dotenv.get(var, "").strip()

    def var(self, provider: str, key: str) -> str:
        """Name of the variable that carries a credential (for hints; never the value)."""
        return self.refs.get((provider, key), (f"{provider.upper()}_{key.upper()}", None))[0]

    def get(self, provider: str, key: str) -> str:
        var, default = self.refs.get((provider, key), (self.var(provider, key), None))
        return self.env_value(var) or (default or "")


_ACTIVE: Credentials | None = None


def activate(eff: dict[str, Any], base_dir: pathlib.Path) -> Credentials:
    global _ACTIVE
    _ACTIVE = Credentials(eff, base_dir)
    return _ACTIVE


def current() -> Credentials:
    return _ACTIVE or Credentials()


def lookup(provider: str, key: str) -> str:
    return current().get(provider, key)


def var(provider: str, key: str) -> str:
    return current().var(provider, key)


def env_value(var_name: str) -> str:
    return current().env_value(var_name)
