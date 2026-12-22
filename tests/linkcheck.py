#!/usr/bin/env python3
"""Verify all relative markdown links across the repository resolve to existing files."""
from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")


def main() -> int:
    md_files = [
        p
        for p in sorted(ROOT.rglob("*.md"))
        if "generated" not in p.parts and ".git" not in p.parts and "node_modules" not in p.parts
    ]
    checked = 0
    errors: list[str] = []

    for md in md_files:
        text = md.read_text(encoding="utf-8")
        # Strip fenced code blocks before extracting links
        cleaned = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
        for m in LINK_RE.finditer(cleaned):
            raw_target = m.group(1).strip()
            if not raw_target or raw_target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            target_path = raw_target.split("#", 1)[0].strip()
            if not target_path:
                continue
            checked += 1
            resolved = (md.parent / target_path).resolve()
            if not resolved.exists():
                errors.append(f"{md.relative_to(ROOT)} -> broken link: {raw_target}")

    if errors:
        for e in errors:
            print(f"FAIL: {e}", file=sys.stderr)
        return 1

    print(f"OK: linkcheck verified {checked} relative link(s) across {len(md_files)} markdown file(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
