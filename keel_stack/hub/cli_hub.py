"""`keel-stack build`: validate stack.yml, then write native configs to generated/hub/.

keel-stack never connects to anything (no providers, no Prometheus / Alertmanager / relay):
reloading, test alerts, silences and uploads are done by people with curl / amtool /
mimirtool, as RUNNING.md and docs/notification-hub-run.md describe."""
from __future__ import annotations

import argparse
import pathlib
import sys
from typing import Any

from ..config import load_raw_yaml, validate_against_schema
from .build import build_files
from .files import sync_to_disk


def out_dir_for(cfg_path: pathlib.Path) -> pathlib.Path:
    return cfg_path.parent / "generated" / "hub"


def _load(config: str) -> tuple[pathlib.Path, dict[str, Any]] | None:
    cfg_path = pathlib.Path(config).resolve()
    if not cfg_path.is_file():
        print(f"error: {cfg_path} not found", file=sys.stderr)
        return None
    raw = load_raw_yaml(cfg_path)
    errs = validate_against_schema(raw)
    if errs:
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
        return None
    if not raw.get("hub"):
        print(f"error: {cfg_path.name} has no `hub:` block; nothing to build (keel-stack init writes a starter)", file=sys.stderr)
        return None
    return cfg_path, raw


def cmd_build(args: argparse.Namespace) -> int:
    from ..validate import print_report, validate_file

    report = validate_file(pathlib.Path(args.config))      # build always validates first
    if report["errors"] or report["warnings"]:
        print_report(report, stream=sys.stderr)
    if report["errors"]:
        return 1
    loaded = _load(args.config)
    if not loaded:
        return 2
    cfg_path, raw = loaded
    hub, files = build_files(raw, cfg_path.parent)
    if hub.errors:
        for e in hub.errors:
            print(f"error: {e}", file=sys.stderr)
        return 1
    out = pathlib.Path(args.out).resolve() if args.out else out_dir_for(cfg_path)
    diff = sync_to_disk(files, out, check_only=bool(args.check))
    drift = diff["created"] or diff["updated"] or diff["removed"]
    if args.check:
        if drift:
            print(f"drift in {out}: {len(diff['created'])} new, {len(diff['updated'])} changed, {len(diff['removed'])} removed", file=sys.stderr)
            return 1
        print(f"OK: {out} is up to date ({len(files)} files)")
        return 0
    print(f"built {out} (target {hub.target}): {len(diff['created'])} created, {len(diff['updated'])} updated, {len(diff['removed'])} removed, {len(diff['unchanged'])} unchanged")
    print(f"  projects: {len(hub.projects)}  resources: {len(hub.resources)}  event mappings: {len(hub.mappings)}  webhooks: " + ", ".join(f"{s} {len(e)}" for s, e in hub.notify.items()))
    print(f"  next: mount / merge these files into your running components, then reload them by hand ({out / 'RUNNING.md'}; docs/notification-hub-run.md)")
    return 0
