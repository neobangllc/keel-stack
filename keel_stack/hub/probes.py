"""Configurable probes: stack.yml `probes:` -> blackbox modules, prober config, scrape jobs, rules.

Each probe names a type (registry PROBE_TYPES) or a plugin (`use:`). Who runs it:
- blackbox_exporter: http, tcp, dns, tls (one generated module per probe);
- keel-prober (services/prober, an image of this repository): script probes and plugins.
Results become Prometheus metrics; generated rules turn them into alerts at the probe's level,
which take the usual path Alertmanager -> alert-relay -> notify webhooks.

Plugins are directories with a plugin.yml (parameters, defaults, command). Built-in plugins
live in keel_stack/hub/plugins/ and ship inside the prober image; a team adds its own under
`plugins/` next to stack.yml (hub.plugins_dir), without changing keel-stack.
Credentials are ${VAR} references only: blackbox reads them from secret files, the prober from
its environment. No generated file holds a value.
"""
from __future__ import annotations

import json
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from .. import credentials as creds
from .. import ingest

SEVERITIES = ("P0", "P1", "P2")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
BUILTIN_PLUGINS = pathlib.Path(__file__).resolve().parent / "plugins"
# Paths inside the prober container (RUNNING.md tells people what to mount there).
PROBER_STACK_DIR = "/etc/keel-prober/stack"     # the directory holding stack.yml, mounted read-only
PROBER_BUILTIN_PLUGINS = "/app/plugins"
PROBER_SECRET = "prober_token"                  # secret file: Prometheus -> keel-prober /metrics
PROBER_TOKEN_ENV = "KEEL_PROBER_TOKEN"
MIN_EVERY = 10.0

COMMON_KEYS = {"type", "use", "every", "for", "level", "project", "timeout", "summary", "runbook_url", "labels"}

# type -> who runs it, required and allowed keys (besides COMMON_KEYS)
PROBE_TYPES: dict[str, dict[str, Any]] = {
    "http": {"runner": "blackbox", "required": ("url",), "allowed": {"url", "method", "headers", "body", "expect", "expire_days", "insecure"}},
    "tcp": {"runner": "blackbox", "required": ("target",), "allowed": {"target", "expect"}},
    "tls": {"runner": "blackbox", "required": ("target",), "allowed": {"target", "expire_days", "expect", "server_name"}},
    "dns": {"runner": "blackbox", "required": ("target",), "allowed": {"target", "server", "record", "expect"}},
    "script": {"runner": "prober", "required": ("run",), "allowed": {"run", "args", "env", "expect"}},
}
EXPECT_KEYS = {
    "http": {"status", "body_contains", "body_not_contains", "body_regex", "max_latency", "follow_redirects"},
    "tcp": {"max_latency"},
    "tls": {"max_latency"},
    "dns": {"answer", "rcode", "max_latency"},
    "script": {"max_latency"},
    "plugin": {"max_latency"},
}
DNS_RECORDS = ("A", "AAAA", "CNAME", "MX", "NS", "TXT", "SRV", "SOA", "CAA", "PTR")
DEFAULT_DNS_SERVER = "1.1.1.1:53"
DEFAULT_EXPIRE_DAYS = {"P1": 14, "P0": 3}


@dataclass
class Probe:
    name: str
    kind: str                       # a PROBE_TYPES key, or "plugin"
    runner: str                     # blackbox | prober
    level: str
    every: float
    for_: float
    timeout: float
    spec: dict[str, Any]
    project: str = ""
    plugin: str = ""
    target: str = ""                # what blackbox probes (URL, host:port, DNS server)
    command: list[str] = field(default_factory=list)
    env: dict[str, dict[str, str]] = field(default_factory=dict)    # prober env: NAME -> {from_env|value}
    secret_files: dict[str, str] = field(default_factory=dict)      # blackbox secret file id -> ${VAR}
    module: dict[str, Any] = field(default_factory=dict)            # blackbox module
    max_latency: float = 0.0
    expire_days: dict[str, float] = field(default_factory=dict)

    @property
    def labels(self) -> dict[str, str]:
        out = {"probe": self.name}
        if self.project:
            out["project"] = self.project
        return out

    def env_vars(self) -> set[str]:
        out = {v["from_env"] for v in self.env.values() if "from_env" in v}
        return out | set(self.secret_files.values())


def _dur(value: Any, where: str, errors: list[str], default: float) -> float:
    try:
        return ingest.parse_duration(value, default)
    except ValueError as exc:
        errors.append(f"{where}: {exc}")
        return default


def _fmt_dur(seconds: float) -> str:
    s = int(round(seconds))
    for unit, n in (("h", 3600), ("m", 60)):
        if s >= n and s % n == 0:
            return f"{s // n}{unit}"
    return f"{s}s"


def _is_ref(value: Any) -> bool:
    return isinstance(value, str) and bool(creds.REF_RE.match(value.strip()))


def _ref_var(value: str) -> str:
    return creds.parse_ref(value.strip())[0]


def secret_id(probe: str, key: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_]", "_", f"probe_{probe}_{key}").lower()


def load_plugins(extra_dir: pathlib.Path | None) -> dict[str, dict[str, Any]]:
    """Plugins by name: built-in ones, then the team's directory (same name overrides)."""
    out: dict[str, dict[str, Any]] = {}
    for base, builtin in ((BUILTIN_PLUGINS, True), (extra_dir, False)):
        if not base or not base.is_dir():
            continue
        for f in sorted(base.glob("*/plugin.yml")):
            meta = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            name = str(meta.get("name") or f.parent.name)
            out[name] = {**meta, "_dir": f.parent, "_builtin": builtin}
    return out


def _env_entry(value: Any, where: str, errors: list[str], secret: bool = False) -> dict[str, str]:
    if _is_ref(value):
        return {"from_env": _ref_var(str(value))}
    if isinstance(value, str) and "${" in value:
        errors.append(f"{where}: write the whole value as one ${{VAR}} reference")
        return {"value": ""}
    if secret:
        errors.append(f"{where}: a secret parameter must be a ${{VAR}} reference (the value lives in .env)")
        return {"value": ""}
    if isinstance(value, (dict, list)):
        errors.append(f"{where}: must be a string, number or boolean")
        return {"value": ""}
    return {"value": "true" if value is True else "false" if value is False else str(value)}


def _rel_inside(base_dir: pathlib.Path, rel: str, where: str, errors: list[str]) -> str:
    """Relative path of a file inside the stack directory ('' and an error otherwise)."""
    p = (base_dir / rel).resolve()
    try:
        out = p.relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        errors.append(f"{where}: {rel!r} must be inside the directory of stack.yml (it is mounted into keel-prober)")
        return ""
    if not p.is_file():
        errors.append(f"{where}: {rel!r} not found")
    return out


def _http_module(p: Probe, s: dict[str, Any], where: str, errors: list[str], secrets_dir: str) -> dict[str, Any]:
    expect = s.get("expect") or {}
    http: dict[str, Any] = {"method": str(s.get("method") or "GET").upper(), "preferred_ip_protocol": "ip4"}
    if http["method"] not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        errors.append(f"{where}.method: an HTTP method (GET, POST, ...)")
    status = expect.get("status")
    if status is not None:
        codes = status if isinstance(status, list) else [status]
        if not all(isinstance(c, int) and 100 <= c <= 599 for c in codes):
            errors.append(f"{where}.expect.status: HTTP status codes, e.g. [200, 204]")
        http["valid_status_codes"] = [int(c) for c in codes if isinstance(c, int)]
    else:
        http["valid_status_codes"] = []          # blackbox default: any 2xx
    headers: dict[str, str] = {}
    for h, v in (s.get("headers") or {}).items():
        hw = f"{where}.headers.{h}"
        if not re.match(r"^[A-Za-z0-9-]+$", str(h)):
            errors.append(f"{hw}: invalid header name")
            continue
        m = re.match(r"^([A-Za-z]+) (\$\{[A-Za-z_][A-Za-z0-9_]*\})$", str(v).strip())
        if str(h).lower() == "authorization" and m:      # Authorization: <scheme> ${VAR}
            sid = secret_id(p.name, "authorization")
            p.secret_files[sid] = _ref_var(m.group(2))
            http["authorization"] = {"type": m.group(1), "credentials_file": f"{secrets_dir}/{sid}"}
        elif _is_ref(v):                                  # Header: ${VAR}
            sid = secret_id(p.name, str(h))
            p.secret_files[sid] = _ref_var(str(v))
            http.setdefault("http_headers", {})[str(h)] = {"files": [f"{secrets_dir}/{sid}"]}
        elif "${" in str(v):
            errors.append(f"{hw}: a secret header is either the whole value ${{VAR}} or Authorization: <scheme> ${{VAR}}")
        else:
            headers[str(h)] = str(v)
    if headers:
        http["headers"] = headers
    body = s.get("body")
    if body is not None:
        if "${" in str(body):
            errors.append(f"{where}.body: the body is sent as written; put secrets in headers (${{VAR}})")
        http["body"] = body if isinstance(body, str) else json.dumps(body, separators=(",", ":"))
    must = [re.escape(str(expect["body_contains"]))] if expect.get("body_contains") else []
    if expect.get("body_regex"):
        try:
            re.compile(str(expect["body_regex"]))
            must.append(str(expect["body_regex"]))
        except re.error as exc:
            errors.append(f"{where}.expect.body_regex: {exc}")
    if must:
        http["fail_if_body_not_matches_regexp"] = must
    if expect.get("body_not_contains"):
        http["fail_if_body_matches_regexp"] = [re.escape(str(expect["body_not_contains"]))]
    if "follow_redirects" in expect:
        http["follow_redirects"] = bool(expect["follow_redirects"])
    if s.get("insecure"):
        http["tls_config"] = {"insecure_skip_verify": True}
    return {"prober": "http", "timeout": _fmt_dur(p.timeout), "http": http}


def _blackbox(p: Probe, s: dict[str, Any], where: str, errors: list[str], secrets_dir: str) -> None:
    kind = p.kind
    if kind == "http":
        url = str(s.get("url") or "")
        if not re.match(r"^https?://", url):
            errors.append(f"{where}.url: an http:// or https:// URL")
        p.target = url
        p.module = _http_module(p, s, where, errors, secrets_dir)
        return
    target = str(s.get("target") or "")
    if kind in ("tcp", "tls"):
        if not re.match(r"^[A-Za-z0-9_.\-\[\]:]+:\d+$", target):
            errors.append(f"{where}.target: host:port, e.g. db.internal:5432")
        p.target = target
        tcp: dict[str, Any] = {"preferred_ip_protocol": "ip4"}
        if kind == "tls":
            host = target.rsplit(":", 1)[0].strip("[]")
            tcp.update({"tls": True, "tls_config": {"server_name": str(s.get("server_name") or host)}})
        p.module = {"prober": "tcp", "timeout": _fmt_dur(p.timeout), "tcp": tcp}
        return
    # dns: resolve `target` (a name) at `server`
    expect = s.get("expect") or {}
    if not re.match(r"^[A-Za-z0-9_.\-]+$", target):
        errors.append(f"{where}.target: the DNS name to resolve, e.g. api.example.com")
    record = str(s.get("record") or "A").upper()
    if record not in DNS_RECORDS:
        errors.append(f"{where}.record: one of {', '.join(DNS_RECORDS)}")
    server = str(s.get("server") or DEFAULT_DNS_SERVER)
    if not re.match(r"^[A-Za-z0-9_.\-\[\]:]+:\d+$", server):
        errors.append(f"{where}.server: host:port of a DNS resolver (default {DEFAULT_DNS_SERVER})")
    p.target = server
    dns: dict[str, Any] = {"query_name": target, "query_type": record, "preferred_ip_protocol": "ip4",
                           "valid_rcodes": [str(expect.get("rcode") or "NOERROR")]}
    if expect.get("answer"):
        try:
            re.compile(str(expect["answer"]))
        except re.error as exc:
            errors.append(f"{where}.expect.answer: {exc}")
        dns["validate_answer_rrs"] = {"fail_if_none_matches_regexp": [str(expect["answer"])]}
    else:
        dns["validate_answer_rrs"] = {"fail_if_none_matches_regexp": [".+"]}   # an empty answer fails
    p.module = {"prober": "dns", "timeout": _fmt_dur(p.timeout), "dns": dns}


def load_probes(raw: dict[str, Any], base_dir: pathlib.Path, projects: set[str], plugins_dir: pathlib.Path | None,
                secrets_dir: str, errors: list[str], demo: bool = False) -> list[Probe]:
    plugins = load_plugins(plugins_dir)
    out: list[Probe] = []
    for name, s in (raw.get("probes") or {}).items():
        where = f"probes.{name}"
        if not NAME_RE.match(str(name)):
            errors.append(f"{where}: names use a-z, 0-9, _ and -")
        if not isinstance(s, dict):
            errors.append(f"{where}: must be a mapping (type: http | tcp | dns | tls | script, or use: <plugin>)")
            continue
        kind, plugin = str(s.get("type") or ""), str(s.get("use") or "")
        if bool(kind) == bool(plugin):
            errors.append(f"{where}: set exactly one of type ({', '.join(PROBE_TYPES)}) or use (a plugin: {', '.join(sorted(plugins)) or 'none'})")
            continue
        meta: dict[str, Any] = {}
        if plugin:
            meta = plugins.get(plugin) or {}
            if not meta:
                errors.append(f"{where}.use: no plugin {plugin!r} (built-in and plugins/: {', '.join(sorted(plugins)) or 'none'})")
                continue
            allowed, required, runner, kind = {"with", "expect"}, (), "prober", "plugin"
        elif kind not in PROBE_TYPES:
            errors.append(f"{where}.type: one of {', '.join(PROBE_TYPES)} (or use: <plugin>)")
            continue
        else:
            t = PROBE_TYPES[kind]
            allowed, required, runner = t["allowed"], t["required"], t["runner"]
        for k in s:
            if k not in COMMON_KEYS | allowed:
                errors.append(f"{where}.{k}: unknown key for {('plugin ' + plugin) if plugin else 'type ' + kind}")
        for k in required:
            if not s.get(k):
                errors.append(f"{where}.{k}: required for type {kind}")
        defaults = meta.get("defaults") or {}
        level = str(s.get("level") or defaults.get("level") or "P1").upper()
        if level not in SEVERITIES:
            errors.append(f"{where}.level: P0, P1 or P2")
            level = "P1"
        every = _dur(s.get("every", defaults.get("every")), f"{where}.every", errors, 60.0)
        if every < MIN_EVERY:
            errors.append(f"{where}.every: at least {int(MIN_EVERY)}s")
        default_timeout = min(10.0 if runner == "blackbox" else 30.0, max(every - 1, 1.0))
        timeout = _dur(s.get("timeout", defaults.get("timeout")), f"{where}.timeout", errors, default_timeout)
        if timeout >= every:
            errors.append(f"{where}.timeout: must be shorter than every ({_fmt_dur(every)})")
        for_ = _dur(s.get("for"), f"{where}.for", errors, every)    # default: two failed checks in a row
        if demo:
            for_ = min(for_, 30.0)
        project = str(s.get("project") or "")
        if project and project not in projects:
            errors.append(f"{where}.project: {project!r} is not declared in projects")
        expect = s.get("expect") or {}
        if not isinstance(expect, dict):
            errors.append(f"{where}.expect: must be a mapping")
            expect = {}
        for k in expect:
            if k not in EXPECT_KEYS[kind]:
                errors.append(f"{where}.expect.{k}: unknown for {kind} (known: {', '.join(sorted(EXPECT_KEYS[kind]))})")
        p = Probe(name=str(name), kind=kind, runner=runner, level=level, every=every, for_=for_, timeout=timeout,
                  spec=s, project=project, plugin=plugin)
        if expect.get("max_latency") is not None:
            p.max_latency = _dur(expect["max_latency"], f"{where}.expect.max_latency", errors, 0.0)
        for k, v in (s.get("labels") or {}).items():
            if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", str(k)) or str(k) in ("severity", "alertname", "probe", "project", "signal"):
                errors.append(f"{where}.labels.{k}: invalid or reserved label name")
        if kind in ("http", "tls"):
            ed = s.get("expire_days", DEFAULT_EXPIRE_DAYS if kind == "tls" else None)
            if ed is not None:
                if not isinstance(ed, dict) or not ed or any(str(k) not in SEVERITIES or not isinstance(v, (int, float)) for k, v in ed.items()):
                    errors.append(f"{where}.expire_days: days per level, e.g. {{P1: 14, P0: 3}}")
                else:
                    p.expire_days = {str(k): float(v) for k, v in ed.items()}
        if runner == "blackbox":
            _blackbox(p, s, where, errors, secrets_dir)
        elif kind == "script":
            rel = _rel_inside(base_dir, str(s.get("run") or ""), f"{where}.run", errors) if s.get("run") else ""
            args = s.get("args") or []
            if not isinstance(args, list) or any("${" in str(a) for a in args):
                errors.append(f"{where}.args: a list of plain strings (pass secrets with env: {{NAME: ${{VAR}}}})")
                args = []
            p.command = [f"{PROBER_STACK_DIR}/{rel}"] + [str(a) for a in args]
            for k, v in (s.get("env") or {}).items():
                if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", str(k)):
                    errors.append(f"{where}.env.{k}: invalid variable name")
                    continue
                p.env[str(k)] = _env_entry(v, f"{where}.env.{k}", errors)
        else:
            _plugin(p, s, meta, base_dir, where, errors)
        out.append(p)
    return out


def _plugin(p: Probe, s: dict[str, Any], meta: dict[str, Any], base_dir: pathlib.Path, where: str, errors: list[str]) -> None:
    params = meta.get("params") or {}
    given = s.get("with") or {}
    if not isinstance(given, dict):
        errors.append(f"{where}.with: must be a mapping of plugin parameters")
        given = {}
    for k in given:
        if k not in params:
            errors.append(f"{where}.with.{k}: plugin {p.plugin} has no parameter {k!r} (has: {', '.join(sorted(params))})")
    for k, spec in params.items():
        spec = spec or {}
        env_name = "KEEL_PARAM_" + re.sub(r"[^A-Za-z0-9]", "_", str(k)).upper()
        if k in given:
            p.env[env_name] = _env_entry(given[k], f"{where}.with.{k}", errors, secret=bool(spec.get("secret")))
        elif spec.get("required"):
            errors.append(f"{where}.with.{k}: required by plugin {p.plugin} ({spec.get('help', '')})")
        elif "default" in spec:
            p.env[env_name] = {"value": str(spec["default"])}
    if p.max_latency:
        p.env["KEEL_PARAM_MAX_LATENCY_SECONDS"] = {"value": f"{p.max_latency:g}"}
    cmd = [str(c) for c in meta.get("command") or []]
    if not cmd:
        errors.append(f"plugin {p.plugin}: plugin.yml needs command (e.g. [python3, check.py])")
        return
    pdir: pathlib.Path = meta["_dir"]
    if meta.get("_builtin"):
        root = f"{PROBER_BUILTIN_PLUGINS}/{pdir.name}"
    else:
        rel = _rel_inside(base_dir, str(pdir / "plugin.yml"), f"plugin {p.plugin}", errors)
        root = f"{PROBER_STACK_DIR}/{rel.rsplit('/', 1)[0]}" if rel else ""
    # a command part that names a file of the plugin directory becomes its container path
    p.command = [f"{root}/{c}" if (pdir / c).is_file() else c for c in cmd]


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def blackbox_modules(probes: list[Probe]) -> dict[str, Any]:
    return {f"probe_{p.name}".replace("-", "_"): p.module for p in probes if p.runner == "blackbox"}


def prober_config(probes: list[Probe]) -> dict[str, Any]:
    return {
        "probes": [{"name": p.name, "command": p.command, "env": p.env, "every_seconds": p.every, "timeout_seconds": p.timeout}
                   for p in probes if p.runner == "prober"],
        "max_concurrency": 8,
    }


def _success_expr(p: Probe) -> str:
    if p.runner == "blackbox":
        return f'probe_success{{job="probe/{p.name}"}}'
    return f'keel_probe_success{{probe="{p.name}"}}'


def _latency_expr(p: Probe) -> str:
    if p.runner == "blackbox":
        return f'probe_duration_seconds{{job="probe/{p.name}"}}'
    return f'keel_probe_latency_seconds{{probe="{p.name}"}}'


def _what(p: Probe) -> str:
    if p.kind == "plugin":
        return f"plugin {p.plugin}"
    if p.kind == "script":
        return f"script {p.spec.get('run')}"
    if p.kind == "dns":
        return f"dns {p.spec.get('target')} ({str(p.spec.get('record') or 'A').upper()})"
    return f"{p.kind} {p.target}"


def _detail(p: Probe) -> str:
    """Annotation template: what went wrong, read from the probe's own metrics at alert time."""
    if p.runner == "prober":
        return '{{ with printf "keel_probe_info{probe=%q}" $labels.probe | query }}{{ . | first | label "message" }}{{ end }}'
    if p.kind == "http":
        return ('{{ with printf "probe_http_status_code{job=%q}" $labels.job | query }}HTTP status {{ . | first | value }}{{ end }}'
                '{{ with printf "probe_failed_due_to_regex{job=%q}" $labels.job | query }}{{ if eq (. | first | value) 1.0 }}, body assertion failed{{ end }}{{ end }}')
    return ""


def rules(probes: list[Probe], level_rules: Any) -> list[dict[str, Any]]:
    """Rule groups for configured probes. level_rules = render._level_rules (threshold bands)."""
    if not probes:
        return []
    out: list[dict[str, Any]] = []
    for p in probes:
        lab = {"severity": p.level, "signal": "metric", "provider": "probe", **p.labels, **{str(k): str(v) for k, v in (p.spec.get("labels") or {}).items()}}
        summary = str(p.spec.get("summary") or f"{p.name}: {_what(p)} failed")
        ann = {"summary": summary, "title": summary}
        if _detail(p):
            ann["description"] = _detail(p)
        if p.spec.get("runbook_url"):
            ann["runbook_url"] = str(p.spec["runbook_url"])
        group = []
        rule: dict[str, Any] = {"alert": "ProbeFailed", "expr": f"{_success_expr(p)} == 0"}
        if p.for_:
            rule["for"] = _fmt_dur(p.for_)
        group.append({**rule, "labels": lab, "annotations": ann})
        if p.max_latency:
            slow = {"alert": "ProbeSlow", "expr": f"{_latency_expr(p)} > {p.max_latency:g}"}
            if p.for_:
                slow["for"] = _fmt_dur(p.for_)
            text = f"{p.name}: {_what(p)} took {{{{ $value | humanizeDuration }}}} (max {_fmt_dur(p.max_latency) if p.max_latency >= 1 else str(p.max_latency) + 's'})"
            group.append({**slow, "labels": lab, "annotations": {"summary": text, "title": text}})
        if p.expire_days:
            sig = {"levels": p.expire_days, "direction": "below"}
            text = f"{p.name}: TLS certificate of {p.target} expires in {{{{ $value | printf \"%.1f\" }}}} days"
            group += level_rules("CertificateExpiring", f'(probe_ssl_earliest_cert_expiry{{job="probe/{p.name}"}} - time()) / 86400', sig,
                                 {k: v for k, v in lab.items() if k != "severity"}, {"summary": text, "title": text})
        if p.runner == "prober":
            stale = p.every * 3 + p.timeout
            sel = f'keel_probe_last_run_timestamp_seconds{{probe="{p.name}"}}'
            text = f"{p.name}: no result from keel-prober for {_fmt_dur(stale)} (prober down, config not loaded, or the check hangs)"
            group.append({"alert": "ProbeStale", "expr": f"max by (probe) (time() - {sel}) > {int(stale)} or absent({sel})", "for": "2m",
                          "labels": {**lab, "severity": "P1"}, "annotations": {"summary": text, "title": text}})
        out.append({"name": f"probe-{p.name}", "rules": group})
    text = "{{ $labels.job }}: the probe runner (blackbox_exporter / keel-prober) cannot be scraped"
    out.append({"name": "probe-runners", "rules": [{
        "alert": "ProbeRunnerDown", "expr": 'up{job=~"probe/.+|hub/probes|hub/prober"} == 0', "for": "5m",
        "labels": {"severity": "P1", "signal": "metric", "provider": "probe"}, "annotations": {"summary": text, "title": text}}]})
    return out
