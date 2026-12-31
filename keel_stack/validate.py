"""`keel-stack validate`: offline format checks for stack.yml (and the files it points at).

Never connects to anything. Checks:
- JSON schema and removed keys (stack.yml);
- notify: P0 / P1 / P2 each list webhooks; named channels carry every setting they need;
- the hub block: provider modules registered, used_by projects declared, thresholds keyed
  P0/P1/P2, mapping files well-formed (and
  their own `examples` pass), credentials only as ${VAR} references;
- .env.example next to stack.yml lists every variable stack.yml references (including the two
  relay tokens and every signature secret a mapping's `verify` needs: alert-relay rejects
  unsigned events when that secret is empty, which validate cannot see).
"""
from __future__ import annotations

import json
import pathlib
import re
import sys
from typing import Any, TextIO

import yaml

from . import ingest
from .config import load_dotenv, validate_against_schema

REF_ANYWHERE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}")


def _referenced_vars(raw: dict[str, Any]) -> set[str]:
    """Every ${VAR} referenced anywhere in stack.yml."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
        elif isinstance(node, str):
            found.update(REF_ANYWHERE.findall(node))

    walk(raw)
    return found


def plaintext_credentials(raw: dict[str, Any]) -> list[str]:
    """Credential slots that hold a literal instead of a ${VAR} reference."""
    from .credentials import REF_RE

    out: list[str] = []

    def slot(where: str, value: Any) -> None:
        if isinstance(value, str) and not REF_RE.match(value.strip()):
            out.append(f"{where}: credentials must be ${{VAR}} references (no plaintext values in stack.yml); put the value in .env")

    hub = raw.get("hub") or {}
    notify_cfg = raw.get("notify") if isinstance(raw.get("notify"), dict) else {}
    for sev, entries in notify_cfg.items():
        for i, e in enumerate(entries if isinstance(entries, list) else []):
            if isinstance(e, str):
                slot(f"notify.{sev}[{i}]", e)
            elif isinstance(e, dict):
                for k, v in e.items():
                    if k not in ("channel", "at"):
                        slot(f"notify.{sev}[{i}].{k}", v)
    for k in ("host", "user", "password"):
        if k in (hub.get("imap") or {}):
            slot(f"hub.imap.{k}", hub["imap"][k])
    for rname, r in (raw.get("resources") or {}).items():
        for k, v in ((r or {}).get("credentials") or {}).items():
            slot(f"resources.{rname}.credentials.{k}", v)
    return out


def _check_mapping_examples(path: pathlib.Path, errors: list[str]) -> None:
    try:
        m = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        errors.append(f"{path.name}: {exc}")
        return
    for ex in m.get("examples") or []:
        doc = ex.get("body") if m.get("kind") == "webhook" else ex.get("email")
        exp = ex.get("expect") or {}
        hit = ingest.match_mapping([m], str(m.get("kind")), str(m.get("name") or ""), doc, ex.get("headers") or {})
        name = f"{path.name}: example {ex.get('name', '?')!r}"
        if exp.get("matched") is False:
            if hit:
                errors.append(f"{name}: expected no match, but the mapping matched")
            continue
        if not hit:
            errors.append(f"{name}: the mapping does not match this example")
            continue
        alert = ingest.build_alert(m, doc, ex.get("lookups") or {}, now=0.0)
        for k, v in (exp.get("labels") or {}).items():
            if alert["labels"].get(k) != str(v):
                errors.append(f"{name}: label {k}={alert['labels'].get(k)!r}, expected {v!r}")
        resolved = alert["endsAt"] == ingest._iso(0.0)
        if exp.get("status") and resolved != (exp["status"] == "resolved"):
            errors.append(f"{name}: status {'resolved' if resolved else 'firing'}, expected {exp['status']}")


def validate_file(cfg_path: pathlib.Path) -> dict[str, Any]:
    cfg_path = cfg_path.resolve()
    report: dict[str, Any] = {"file": str(cfg_path), "errors": [], "warnings": []}
    errors, warnings = report["errors"], report["warnings"]
    if not cfg_path.is_file():
        errors.append(f"{cfg_path} not found (keel-stack init writes a starter)")
        return report
    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        errors.append(f"{cfg_path.name}: not valid YAML: {exc}")
        return report
    if not isinstance(raw, dict):
        errors.append(f"{cfg_path.name}: root must be a mapping")
        return report
    plain = plaintext_credentials(raw)
    errors.extend(plain)
    schema_errs = validate_against_schema(raw)
    if schema_errs:
        errors.extend(schema_errs)
        return report
    if plain:
        return report
    base = cfg_path.parent

    # hub
    if raw.get("hub"):
        from .hub.model import load_hub

        hub = load_hub(raw, base)
        errors.extend(hub.errors)
        warnings.extend(hub.warnings)
        for rel in (raw["hub"].get("mappings") or []):
            p = (base / str(rel))
            if p.is_file():
                _check_mapping_examples(p, errors)
        # named channels carry every setting they need ("auto" entries are detected by the relay)
        from . import notify

        for sev, entries in hub.notify.items():
            for i, e in enumerate(entries):
                if e["channel"] not in notify.CHANNELS:
                    continue
                fake_env = {v: "set" for k, v in e.items() if k.endswith("_env")}
                for problem in notify.get_channel(e["channel"]).config_errors(e, fake_env):
                    errors.append(f"notify.{sev}[{i}]: {problem}")

    # .env.example covers every referenced variable
    referenced = _referenced_vars(raw)
    if raw.get("hub"):
        referenced |= set(hub.env_vars())
    env_example = base / ".env.example"
    if referenced:
        if not env_example.is_file():
            errors.append(f".env.example is missing next to {cfg_path.name}; it must list: {', '.join(sorted(referenced))} (keel-stack init writes one)")
        else:
            listed = set(load_dotenv(env_example)) | set(re.findall(r"^\s*#?\s*([A-Za-z_][A-Za-z0-9_]*)=", env_example.read_text(encoding="utf-8"), re.M))
            missing = sorted(referenced - listed)
            if missing:
                errors.append(f".env.example does not list: {', '.join(missing)}")
            for m in (hub.mappings if raw.get("hub") else []):
                env = ingest.signature_secret_env(m) if m.get("verify") else ""
                if env in missing:
                    errors.append(f"mapping {m.get('provider')}.{m.get('kind')} verifies signatures with {env}: list it in .env.example and set it "
                                  "in .env (alert-relay rejects every event of this mapping while it is empty)")
    if raw.get("hub"):
        for m in hub.mappings:
            if m.get("accept_query_token") and not m.get("verify"):
                warnings.append(f"mapping {m.get('provider')}.{m.get('kind')}: accept_query_token lets senders put the ingest token in the URL "
                                "(it ends up in their logs); use it only for senders that can neither set a header nor sign")
    return report


def print_report(report: dict[str, Any], stream: TextIO = sys.stdout) -> None:
    for w in report["warnings"]:
        print(f"warning: {w}", file=stream)
    for e in report["errors"]:
        print(f"error: {e}", file=stream)


def cmd_validate(args: Any) -> int:
    report = validate_file(pathlib.Path(args.config))
    report["ok"] = not report["errors"] and not (args.strict and report["warnings"])
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_report(report, sys.stderr)
        if report["ok"]:
            print(f"OK: {pathlib.Path(args.config).name} is valid" + (f" ({len(report['warnings'])} warning(s))" if report["warnings"] else ""))
    return 0 if report["ok"] else 1
