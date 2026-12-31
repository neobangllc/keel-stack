"""`keel-stack init`: write a commented starter stack.yml and a matching .env.example.

Existing files are never overwritten unless --force. Nothing is contacted."""
from __future__ import annotations

import pathlib
import sys
from typing import Any

import yaml

TEMPLATES = pathlib.Path(__file__).resolve().parent / "templates"
EXAMPLES = ("minimal", "team")


def env_example_text(stack_text: str, base: pathlib.Path) -> str:
    """One line per variable stack.yml references (the hub needs + any other ${VAR})."""
    from .hub.model import load_hub
    from .validate import _referenced_vars

    raw = yaml.safe_load(stack_text) or {}
    names = set(_referenced_vars(raw))
    if raw.get("hub"):
        names |= set(load_hub(raw, base).env_vars())
    lines = [
        "# Connection keys for the components and services stack.yml refers to.",
        "# Copy to .env, fill in the values, and give .env to whatever runs alert-relay (and the exporters).",
        "# Never commit .env. keel-stack never reads these values; `keel-stack validate` only checks that",
        "# every variable stack.yml references is listed here.",
    ]
    return "\n".join(lines + [f"{n}=" for n in sorted(names)]) + "\n"


def cmd_init(args: Any) -> int:
    example = str(args.example)
    src = TEMPLATES / example
    dest = pathlib.Path(args.dir).resolve()
    dest.mkdir(parents=True, exist_ok=True)
    planned: dict[pathlib.Path, str] = {}
    executable: set[pathlib.Path] = set()
    for f in sorted(src.rglob("*")):
        if f.is_file() and "__pycache__" not in f.parts:
            planned[dest / f.relative_to(src)] = f.read_text(encoding="utf-8")
            if f.stat().st_mode & 0o111:
                executable.add(dest / f.relative_to(src))   # probe scripts keep their executable bit
    stack_text = planned[dest / "stack.yml"]
    planned[dest / ".env.example"] = env_example_text(stack_text, src)
    written, skipped = [], []
    for path, text in planned.items():
        if path.exists() and not args.force:
            skipped.append(path)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if path in executable:
            path.chmod(path.stat().st_mode | 0o755)
        written.append(path)
    for p in written:
        print(f"wrote {p}")
    for p in skipped:
        print(f"kept {p} (exists; use --force to overwrite)", file=sys.stderr)
    print(f"next: edit {dest / 'stack.yml'}, copy .env.example to .env and fill it in, then `keel-stack validate` and `keel-stack build`")
    return 0
