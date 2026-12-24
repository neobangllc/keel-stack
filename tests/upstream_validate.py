#!/usr/bin/env python3
"""Validate rendered configs with the real upstream binaries.

The main suite checks the *shape* of generated files; this script asks the
actual tools whether they would accept them, using the same versions as the
images pinned in generated Compose:

  promtool check rules           alerts/rules.yml (vmalert / Prometheus rules)
  promtool check config          prometheus/prometheus.yml, metrics/scrape.yml
  amtool check-config            alertmanager/alertmanager.yml
  blackbox_exporter --config.check  blackbox/blackbox.yml
  otelcol-contrib validate       otel/otel-collector.yaml

Matrix: every provider combo in tests/test_suite.py, every examples/*.stack.yml,
and the root stack.yml. Also the notification hub (`keel-stack build`) for examples/notification-hub (both
deploy targets): promtool check config / rules, amtool, blackbox_exporter, and a
generated promtool unit test per provider module that checks its P0/P1/P2 thresholds.

Tools are looked up via $PROMTOOL / $AMTOOL / $BLACKBOX_EXPORTER / $OTELCOL or
on PATH (install pinned copies with tests/install_upstream_tools.sh). A missing
tool is skipped unless KEEL_STACK_REQUIRE_UPSTREAM=1 (set in CI). A tool whose
version differs from the rendered image tag is always a failure, so CI pins
cannot silently drift from the renderer.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import yaml  # noqa: E402

from keel_stack.config import load_raw_yaml, resolve_config  # noqa: E402
from keel_stack.renderers import render_all, sync_to_disk  # noqa: E402
from test_suite import PROVIDER_COMBOS  # noqa: E402

# tool key -> (env var, binary name, image repository whose tag must match)
TOOLS: dict[str, tuple[str, str, str]] = {
    "promtool": ("PROMTOOL", "promtool", "prom/prometheus"),
    "amtool": ("AMTOOL", "amtool", "prom/alertmanager"),
    "blackbox": ("BLACKBOX_EXPORTER", "blackbox_exporter", "prom/blackbox-exporter"),
    "otelcol": ("OTELCOL", "otelcol-contrib", "otel/opentelemetry-collector-contrib"),
}

PASSED = 0
FAILED = 0
SKIPPED = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED, FAILED
    if cond:
        PASSED += 1
        print(f"  [PASS] {name}")
    else:
        FAILED += 1
        print(f"  [FAIL] {name}" + (f"\n{detail}" if detail else ""), file=sys.stderr)


def find_tool(key: str) -> str | None:
    env_var, binary, _ = TOOLS[key]
    explicit = os.environ.get(env_var, "").strip()
    if explicit:
        return explicit if os.access(explicit, os.X_OK) else None
    return shutil.which(binary)


def tool_version(path: str) -> str:
    proc = subprocess.run([path, "--version"], capture_output=True, text=True)
    m = re.search(r"version (\d+\.\d+\.\d+)", proc.stdout + proc.stderr)
    return m.group(1) if m else ""


def run(cmd: list[str], env: dict[str, str] | None = None) -> tuple[bool, str]:
    # Run outside the repo: otelcol-contrib drops a .cache/ (snowflake OCSP) into cwd.
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=tempfile.gettempdir())
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()


def matrix() -> list[tuple[str, dict[str, Any], pathlib.Path]]:
    out: list[tuple[str, dict[str, Any], pathlib.Path]] = [
        (label, cfg, REPO_ROOT) for label, cfg in PROVIDER_COMBOS
    ]
    for ex in sorted((REPO_ROOT / "examples").glob("*.stack.yml")):
        out.append((f"examples/{ex.name}", load_raw_yaml(ex), ex.parent))
    out.append(("stack.yml", load_raw_yaml(REPO_ROOT / "stack.yml"), REPO_ROOT))
    return out


def _series(line: str, extra: dict[str, str]) -> tuple[str, str]:
    m = re.match(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(\S+)$", line.strip())
    if not m:
        raise ValueError(f"bad sample line {line!r}")
    name, labels, value = m.group(1), (m.group(2) or "{}")[1:-1], m.group(3)
    parts = [p for p in labels.split(",") if p.strip()] + [f'{k}="{v}"' for k, v in extra.items()]
    return f"{name}{{{', '.join(parts)}}}", value


def module_threshold_tests(td: pathlib.Path) -> list[pathlib.Path]:
    """One promtool unit-test file per provider module with samples: each level's sample must
    fire every signal that defines that level, and the normal sample must fire nothing."""
    from keel_stack.hub.model import load_modules
    from keel_stack.hub.render import _level_rules

    out: list[pathlib.Path] = []
    for name, mod in sorted(load_modules().items()):
        pull = mod.get("pull") or {}
        samples = mod.get("test_samples") or mod.get("demo_samples") or {}
        signals = pull.get("signals") or {}
        if not samples or not signals:
            continue
        if pull.get("kind") == "blackbox":
            sel, extra = 'job="hub/probes"', {"job": "hub/probes"}
        else:
            sel, extra = 'resource="r"', {"resource": "r", "provider": name}
        rules = []
        for sname, sig in signals.items():
            rules += _level_rules(str(sig["alertname"]), str(sig["expr"]) % {"sel": sel}, sig, {}, {"summary": "s"})
        (td / f"{name}.rules.yml").write_text(yaml.safe_dump({"groups": [{"name": name, "rules": rules}]}, sort_keys=False))
        tests = []
        for level, text in samples.items():
            series = [_series(l, extra) for l in str(text).splitlines() if l.strip()]
            exprs = []
            for sig in signals.values():
                if level == "normal":
                    exprs.append({"expr": f'count(ALERTS{{alertname="{sig["alertname"]}",alertstate="firing"}})', "eval_time": "30m", "exp_samples": []})
                elif level in (sig.get("levels") or {}):
                    exprs.append({"expr": f'count(ALERTS{{alertname="{sig["alertname"]}",severity="{level}",alertstate="firing"}})', "eval_time": "30m",
                                  "exp_samples": [{"labels": "{}", "value": 1}]})
            tests.append({"interval": "1m", "input_series": [{"series": s, "values": f"{v}+0x40"} for s, v in series], "promql_expr_test": exprs})
        f = td / f"{name}.test.yml"
        f.write_text(yaml.safe_dump({"rule_files": [f"{name}.rules.yml"], "evaluation_interval": "1m", "tests": tests}, sort_keys=False))
        out.append(f)
    return out


def hub_validate(tools: dict[str, str], image_tags: dict[str, set[str]]) -> None:
    from keel_stack.hub.build import build_files

    # The pinned images for running hub configs (images.py, also used by docs/run/docker-compose.yml)
    # must match the validator versions.
    from keel_stack.hub.images import IMAGES

    for ref in IMAGES.values():
        repo, _, tag = ref.rpartition(":")
        image_tags.setdefault(repo, set()).add(tag)
    examples = [
        ("notification-hub/demo", REPO_ROOT / "examples" / "notification-hub" / "demo" / "stack.yml", None),
        ("notification-hub", REPO_ROOT / "examples" / "notification-hub" / "stack.yml", None),
        ("notification-hub@grafana-cloud", REPO_ROOT / "examples" / "notification-hub" / "stack.yml", "grafana-cloud"),
    ]
    for label, path, target in examples:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if target:
            raw["hub"]["target"] = target
        hub, files = build_files(raw, path.parent)
        check(f"[hub {label}] keel-stack build", not hub.errors, "; ".join(hub.errors))
        if hub.errors:
            continue
        with tempfile.TemporaryDirectory(prefix="keel-hub-upstream-") as td:
            out = pathlib.Path(td)
            sync_to_disk(files, out, check_only=False)
            if "promtool" in tools:
                if (out / "prometheus/prometheus.yml").is_file():
                    ok, msg = run([tools["promtool"], "check", "config", "--syntax-only", str(out / "prometheus/prometheus.yml")])
                    check(f"[hub {label}] promtool check config", ok, msg)
                ok, msg = run([tools["promtool"], "check", "rules", str(out / "prometheus/rules/hub.rules.yml")])
                check(f"[hub {label}] promtool check rules", ok, msg)
            if "amtool" in tools:
                ok, msg = run([tools["amtool"], "check-config", str(out / "alertmanager/alertmanager.yml")])
                check(f"[hub {label}] amtool check-config", ok, msg)
            if "blackbox" in tools and (out / "blackbox/blackbox.yml").is_file():
                ok, msg = run([tools["blackbox"], "--config.check", f"--config.file={out / 'blackbox/blackbox.yml'}"])
                check(f"[hub {label}] blackbox_exporter --config.check", ok, msg)
    if "promtool" in tools:
        with tempfile.TemporaryDirectory(prefix="keel-hub-thresholds-") as td:
            for f in module_threshold_tests(pathlib.Path(td)):
                proc = subprocess.run([tools["promtool"], "test", "rules", f.name], capture_output=True, text=True, cwd=td)
                check(f"[hub module {f.stem.split('.')[0]}] promtool test: P0/P1/P2 thresholds fire as declared", proc.returncode == 0, (proc.stdout + proc.stderr).strip())


def main() -> int:
    global SKIPPED
    require = os.environ.get("KEEL_STACK_REQUIRE_UPSTREAM", "") == "1"
    tools: dict[str, str] = {}
    for key in TOOLS:
        path = find_tool(key)
        if path:
            tools[key] = path
        elif require:
            check(f"{TOOLS[key][1]} available", False, "set KEEL_STACK_REQUIRE_UPSTREAM=0 or run tests/install_upstream_tools.sh")
        else:
            SKIPPED += 1
            print(f"  [SKIP] {TOOLS[key][1]} not found (install with tests/install_upstream_tools.sh)")

    versions = {key: tool_version(path) for key, path in tools.items()}
    # Images seen across the matrix, by repository -> set of tags.
    image_tags: dict[str, set[str]] = {}

    for label, raw, base_dir in matrix():
        eff = resolve_config(raw)
        files, _ = render_all(eff, base_dir)
        for repo, tag in re.findall(r"image:\s*['\"]?([^\s:'\"]+):([^\s'\"]+)", files["docker-compose.yml"]):
            image_tags.setdefault(repo, set()).add(tag)

        with tempfile.TemporaryDirectory(prefix="keel-stack-upstream-") as td:
            gen = pathlib.Path(td) / "generated"
            sync_to_disk(files, gen, check_only=False)

            def present(rel: str) -> pathlib.Path | None:
                p = gen / rel
                return p if p.is_file() else None

            if "promtool" in tools:
                if rules := present("alerts/rules.yml"):
                    ok, out = run([tools["promtool"], "check", "rules", str(rules)])
                    check(f"[{label}] promtool check rules", ok, out)
                for rel in ("prometheus/prometheus.yml", "metrics/scrape.yml"):
                    if cfg := present(rel):
                        ok, out = run([tools["promtool"], "check", "config", "--syntax-only", str(cfg)])
                        check(f"[{label}] promtool check config {rel}", ok, out)
            if "amtool" in tools and (am := present("alertmanager/alertmanager.yml")):
                ok, out = run([tools["amtool"], "check-config", str(am)])
                check(f"[{label}] amtool check-config", ok, out)
            if "blackbox" in tools and (bb := present("blackbox/blackbox.yml")):
                ok, out = run([tools["blackbox"], "--config.check", f"--config.file={bb}"])
                check(f"[{label}] blackbox_exporter --config.check", ok, out)
            if "otelcol" in tools and (oc := present("otel/otel-collector.yaml")):
                # Secrets come from .env at runtime; some exporters (datadog) reject an
                # empty key at validate time, so give every referenced var a placeholder.
                env_vars = set(re.findall(r"\$\{env:([A-Za-z_][A-Za-z0-9_]*)", oc.read_text(encoding="utf-8")))
                # sigv4auth (aws-amp) resolves AWS credentials at startup, so stub those too.
                env_vars |= {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"}
                env = {**os.environ, **{v: "placeholder" for v in env_vars if not os.environ.get(v)}}
                ok, out = run([tools["otelcol"], "validate", f"--config={oc}"], env)
                check(f"[{label}] otelcol-contrib validate", ok, out)

    # Notification hub: build the examples (both deploy targets) and validate the output,
    # then check every provider module's thresholds with promtool unit tests.
    hub_validate(tools, image_tags)

    for key, version in versions.items():
        _, binary, repo = TOOLS[key]
        tags = {t.lstrip("v") for t in image_tags.get(repo, set())}
        check(
            f"{binary} {version or '?'} matches rendered {repo} image tag(s) {sorted(tags) or '[]'}",
            bool(version) and (not tags or tags == {version}),
            "update tests/install_upstream_tools.sh to match the renderer image tag",
        )

    print(f"\nUpstream validation: {PASSED} passed, {FAILED} failed, {SKIPPED} tool(s) skipped.")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
