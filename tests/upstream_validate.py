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
and the root stack.yml. Also the hand-written sample output in
examples/notification-hub/rendered/ (design draft, docs/notification-hub.md):
promtool check config / rules, promtool test rules, amtool, blackbox_exporter.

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

    # Static design sample: examples/notification-hub/rendered (not produced by the renderer).
    hub = REPO_ROOT / "examples" / "notification-hub" / "rendered"
    if hub.is_dir():
        label = "examples/notification-hub"
        if "promtool" in tools:
            ok, out = run([tools["promtool"], "check", "config", "--syntax-only", str(hub / "prometheus" / "prometheus.yml")])
            check(f"[{label}] promtool check config", ok, out)
            for rules in sorted((hub / "prometheus" / "rules").glob("*.rules.yml")):
                ok, out = run([tools["promtool"], "check", "rules", str(rules)])
                check(f"[{label}] promtool check rules {rules.name}", ok, out)
            for tests in sorted((hub / "prometheus" / "rules").glob("*.test.yml")):
                proc = subprocess.run([tools["promtool"], "test", "rules", tests.name], capture_output=True, text=True, cwd=tests.parent)
                check(f"[{label}] promtool test rules {tests.name}", proc.returncode == 0, (proc.stdout + proc.stderr).strip())
        if "amtool" in tools:
            ok, out = run([tools["amtool"], "check-config", str(hub / "alertmanager" / "alertmanager.yml")])
            check(f"[{label}] amtool check-config", ok, out)
        if "blackbox" in tools:
            ok, out = run([tools["blackbox"], "--config.check", f"--config.file={hub / 'blackbox' / 'blackbox.yml'}"])
            check(f"[{label}] blackbox_exporter --config.check", ok, out)
        compose = (hub / "docker-compose.yml").read_text(encoding="utf-8")
        for repo, tag in re.findall(r"image:\s*['\"]?([^\s:'\"]+):([^\s'\"]+)", compose):
            image_tags.setdefault(repo, set()).add(tag)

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
