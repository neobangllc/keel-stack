"""Credential references. stack.yml never holds a secret: every credential is a `${VAR}`
(or `${VAR:-default}`) reference to a variable that lives in `.env` / the environment of
whoever runs the components. keel-stack itself never reads the values."""
from __future__ import annotations

import re

REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}$")


def parse_ref(value: str) -> tuple[str, str | None]:
    """('VAR', default or None) for a `${VAR}` / `${VAR:-default}` reference."""
    m = REF_RE.match(str(value).strip())
    if not m:
        raise ValueError(f"credential must be a ${{VAR}} reference, got {value!r}")
    return m.group(1), m.group(2)
