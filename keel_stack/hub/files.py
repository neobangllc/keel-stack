"""Deterministic writes of generated files (keel-stack build)."""
from __future__ import annotations

import pathlib


def sync_to_disk(files: dict[str, str], out_dir: pathlib.Path, check_only: bool = False) -> dict[str, list[str]]:
    """Write rendered files deterministically or check for drift against out_dir."""
    created: list[str] = []
    updated: list[str] = []
    removed: list[str] = []
    unchanged: list[str] = []

    expected_rel = set(files.keys())
    existing_rel: set[str] = set()
    if out_dir.is_dir():
        for p in out_dir.rglob("*"):
            if p.is_file():
                existing_rel.add(p.relative_to(out_dir).as_posix())

    for rel in sorted(expected_rel):
        target = out_dir / rel
        content = files[rel]
        if target.is_file():
            if target.read_text(encoding="utf-8") == content:
                unchanged.append(rel)
                continue
            updated.append(rel)
        else:
            created.append(rel)
        if not check_only:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")

    for rel in sorted(existing_rel - expected_rel):
        removed.append(rel)
        if not check_only:
            p = out_dir / rel
            p.unlink(missing_ok=True)

    # Prune empty directories when writing
    if not check_only and out_dir.is_dir():
        for d in sorted((p for p in out_dir.rglob("*") if p.is_dir()), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass

    return {
        "created": created,
        "updated": updated,
        "removed": removed,
        "unchanged": unchanged,
    }
