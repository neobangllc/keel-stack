"""keel-stack CLI: format checks and configuration scaffolding only.

Three commands: `init` (starter stack.yml + .env.example), `validate` (offline format checks)
and `build` (native configs for your Prometheus / Alertmanager / exporters / alert-relay).
keel-stack never connects to providers or to running components; people do that, with the
equivalents listed in REMOVED below and in docs/notification-hub-run.md.
"""
from __future__ import annotations

import argparse
import sys

from . import __version__

RUN_DOC = "docs/notification-hub-run.md"

# Removed commands -> one-line migration hint (exit 2).
REMOVED: dict[str, str] = {
    "check": "renamed: use `keel-stack validate`",
    "doctor": f"removed in v0.8.0: check components by hand with the checklist in generated/hub/RUNNING.md ({RUN_DOC} §4)",
    "verify": f"removed in v0.8.0: send test alerts with curl POST <alertmanager>/api/v2/alerts (examples per severity in generated/hub/RUNNING.md, {RUN_DOC} §4)",
    "silence": f"removed in v0.8.0: use `amtool silence add|query|expire` or the Alertmanager UI ({RUN_DOC} §4)",
    "digest": f"removed in v0.8.0: curl -X POST -H 'Authorization: Bearer $ALERT_RELAY_WEBHOOK_TOKEN' <relay>/digest/flush (GET /digest to look) ({RUN_DOC} §4)",
    "deploy": f"removed in v0.8.0: upload generated/hub rules and alertmanager.yml with mimirtool / cortextool ({RUN_DOC} §6)",
    "plan": "removed in v0.8.0: wire providers by hand with the per-resource checklist in generated/hub/RUNNING.md",
    "apply": "removed in v0.8.0: wire providers by hand with the per-resource checklist in generated/hub/RUNNING.md",
    "setup": "removed in v0.8.0: wire providers by hand with the per-resource checklist in generated/hub/RUNNING.md",
    "notify-test": f"removed in v0.8.0: send a test alert through Alertmanager with curl ({RUN_DOC} §4)",
    "sync": f"removed in v0.7.0: keel-stack no longer renders a self-hosted stack; use `keel-stack build` ({RUN_DOC})",
    "up": f"removed in v0.7.0: keel-stack does not start containers; run your components yourself ({RUN_DOC})",
    "down": f"removed in v0.7.0: keel-stack does not start containers; stop your components yourself ({RUN_DOC})",
    "status": f"removed in v0.7.0: see {RUN_DOC} §4 for checking running components",
}


def cmd_removed(args: argparse.Namespace) -> int:
    print(f"keel-stack {args.command}: {REMOVED[args.command]}", file=sys.stderr)
    return 2


def build_parser() -> argparse.ArgumentParser:
    from .hub.cli_hub import cmd_build
    from .init import EXAMPLES, cmd_init
    from .validate import cmd_validate

    p = argparse.ArgumentParser(
        prog="keel-stack",
        description="Format checks and configuration scaffolding for a team's alerting: stack.yml decides severities and "
        "notifications, .env holds connection keys, everything else is done by people.",
    )
    p.add_argument("--version", action="version", version=f"keel-stack {__version__}")
    sub = p.add_subparsers(dest="command", required=True, metavar="{init,validate,build}")

    pi = sub.add_parser("init", help="Write a commented starter stack.yml and .env.example (never overwrites without --force)")
    pi.add_argument("--example", choices=EXAMPLES, default="minimal", help="minimal (one project) or team (several projects, shared resources)")
    pi.add_argument("--dir", default=".", help="Target directory (default: current directory)")
    pi.add_argument("--force", action="store_true", help="Overwrite existing files")
    pi.set_defaults(func=cmd_init)

    pv = sub.add_parser("validate", help="Offline format check of stack.yml, its mapping files and .env.example (exit 1 on errors)")
    pv.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    pv.add_argument("--json", action="store_true", help="Machine-readable output")
    pv.add_argument("--strict", action="store_true", help="Treat warnings as errors")
    pv.set_defaults(func=cmd_validate)

    pb = sub.add_parser("build", help="Validate, then write native configs to generated/hub/ (never connects to anything)")
    pb.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    pb.add_argument("--out", help="Output directory (default: generated/hub next to stack.yml)")
    pb.add_argument("--check", action="store_true", help="Exit 1 if the output is out of date (CI)")
    pb.set_defaults(func=cmd_build)

    for name in REMOVED:
        pr = sub.add_parser(name, add_help=False)
        pr.add_argument("rest", nargs=argparse.REMAINDER)
        pr.set_defaults(func=cmd_removed)
    return p


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in REMOVED:  # before argparse, so any flags of the old command are accepted
        return cmd_removed(argparse.Namespace(command=argv[0]))
    args = build_parser().parse_args(argv)
    return int(args.func(args))
