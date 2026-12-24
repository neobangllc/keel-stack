"""Notification hub model: stack.yml `hub` / `resources` / `projects` -> one resolved Hub.

Everything provider-specific comes from data files:
- keel_stack/hub/providers/<provider>.yml   metric/event source modules (signals, thresholds, auth)
- keel_stack/hub/mappings/<provider>.<kind>.yml  event mappings (see keel_stack/ingest.py)
Teams add their own with hub.providers_dir / hub.mappings. No code here names a provider.
"""
from __future__ import annotations

import copy
import pathlib
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from .. import credentials as creds
from .. import ingest, notify

HUB_DIR = pathlib.Path(__file__).resolve().parent
BUILTIN_PROVIDERS = HUB_DIR / "providers"
BUILTIN_MAPPINGS = HUB_DIR / "mappings"
SEVERITIES = ("P0", "P1", "P2")
TIERS = ("critical", "standard", "best-effort")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

DEFAULT_TIERS: dict[str, dict[str, Any]] = {
    "P0": {"route": "p0_prod", "repeat": "30m"},
    "P1": {"route": "p1_ops", "repeat": "4h"},
    "P2": {"route": "p2_digest", "repeat": "24h"},
}
DEMO_FOR = "30s"
# host:port each generated config uses to reach the other components (hub.endpoints overrides);
# the defaults match the service names of the reference docs/run/docker-compose.yml.
DEFAULT_ENDPOINTS = {"alertmanager": "alertmanager:9093", "relay": "alert-relay:9095", "probe": "blackbox:9115", "json_exporter": "json-exporter:7979"}
PROBE_PROVIDER = "blackbox"   # provider module used for projects.*.probes (hub.probe_provider overrides)


@dataclass
class Resource:
    name: str
    provider: str
    module: dict[str, Any]
    spec: dict[str, Any]
    credentials: dict[str, str]          # credential key -> env var name
    signals: dict[str, dict[str, Any]]   # resolved pull signals (module + overrides)
    pull: bool
    push: list[str]
    delivery: str                        # hub | native
    used_by: list[str]
    demo: bool = False


@dataclass
class Project:
    name: str
    tier: str = "standard"
    probes: list[str] = field(default_factory=list)
    heartbeats: list[dict[str, Any]] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)          # owner/repo (code hosting events, e.g. CI runs)
    runbook: str = ""
    source: str = "stack.yml"


@dataclass
class Hub:
    name: str
    base_dir: pathlib.Path
    target: str
    public_url: str
    timezone: str
    demo: bool
    tiers: dict[str, dict[str, Any]]
    routes: dict[str, list[dict[str, Any]]]
    digest: dict[str, Any]
    email_sources: list[str]
    imap: dict[str, Any]
    resources: list[Resource]
    projects: list[Project]
    mappings: list[dict[str, Any]]
    probe_module: dict[str, Any]
    probe_signals: dict[str, dict[str, Any]]
    relay_token_env: str = "ALERT_RELAY_WEBHOOK_TOKEN"
    endpoints: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ENDPOINTS))
    secrets_dir: str = "/run/secrets"
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def env_vars(self) -> list[str]:
        """Every environment variable the generated stack reads (never their values)."""
        out: set[str] = {self.relay_token_env}
        for entries in self.routes.values():
            for e in entries:
                out.update(v for k, v in e.items() if k.endswith("_env") and v)
        for r in self.resources:
            out.update(r.credentials.values())
        for m in self.mappings:
            for spec in (m.get("verify") or {}).values():
                if isinstance(spec, dict) and spec.get("secret_env"):
                    out.add(str(spec["secret_env"]))
        for key in ("host_env", "user_env", "password_env"):
            if self.imap.get(key):
                out.add(str(self.imap[key]))
        return sorted(out)

    def pull_resources(self) -> list[Resource]:
        return [r for r in self.resources if r.pull and r.delivery == "hub"]

    def lookups(self) -> dict[str, dict[str, str]]:
        by_id: dict[str, str] = {}
        for r in self.resources:
            id_field = str(r.module.get("id_field") or "")
            if id_field and r.spec.get(id_field):
                by_id[str(r.spec[id_field])] = r.name
        by_alias: dict[str, str] = {}
        for p in self.projects:
            by_alias[p.name] = p.name
            for a in p.aliases + p.repos:
                by_alias[str(a)] = p.name
        return {"resources.by_id": by_id, "projects.by_alias": by_alias, "projects.tier": {p.name: p.tier for p in self.projects}}


def _load_yaml(path: pathlib.Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: must be a YAML mapping")
    return data


def load_modules(extra_dir: pathlib.Path | None = None) -> dict[str, dict[str, Any]]:
    """Provider modules by name: built-in, then the team's directory (same name overrides)."""
    mods: dict[str, dict[str, Any]] = {}
    for d in [BUILTIN_PROVIDERS] + ([extra_dir] if extra_dir else []):
        if d and d.is_dir():
            for p in sorted(d.glob("*.yml")):
                m = _load_yaml(p)
                mods[str(m.get("provider") or p.stem)] = m
    return mods


def load_builtin_mappings() -> dict[str, dict[str, Any]]:
    """Mappings by file stem, e.g. 'sentry.webhook'."""
    return {p.stem: _load_yaml(p) for p in sorted(BUILTIN_MAPPINGS.glob("*.yml"))}


def _ref(value: Any, where: str, errors: list[str]) -> str:
    """'${VAR}' -> 'VAR'. Literal secrets are rejected (credentials come from the environment only)."""
    try:
        var, _default = creds.parse_ref(str(value))
        return var
    except ValueError:
        errors.append(f"{where}: must be a ${{VAR}} reference, not a literal value")
        return ""


def _route_entry(raw: dict[str, Any], where: str, errors: list[str], mentions: dict[str, dict[str, str]]) -> dict[str, Any]:
    """stack.yml route entry -> relay channel entry: `key: ${VAR}` becomes `key_env: VAR`."""
    channel = str(raw.get("channel") or "").lower()
    if channel not in notify.CHANNELS:
        errors.append(f"{where}: unknown channel {channel!r} (known: {', '.join(sorted(notify.CHANNELS))})")
    entry: dict[str, Any] = {"channel": channel}
    for key, val in raw.items():
        if key in ("channel", "mention"):
            continue
        if key.endswith("_env"):
            entry[key] = str(val)
        elif isinstance(val, str) and val.strip().startswith("${"):
            entry[f"{key}_env"] = _ref(val, f"{where}.{key}", errors)
        else:
            errors.append(f"{where}.{key}: channel settings must be ${{VAR}} references")
    if raw.get("mention"):
        entry["mention_names"] = [str(m) for m in raw["mention"]]
    return entry


def _signal_overrides(module_signals: dict[str, Any], overrides: Any, where: str, errors: list[str], demo: bool) -> dict[str, dict[str, Any]]:
    out = copy.deepcopy(module_signals or {})
    if overrides in (None, True):
        overrides = {}
    if not isinstance(overrides, dict):
        errors.append(f"{where}: must be a mapping of signal -> thresholds")
        return out
    for sig, ov in overrides.items():
        if sig not in out:
            errors.append(f"{where}: unknown signal {sig!r} (module has: {', '.join(sorted(out)) or 'none'})")
            continue
        if ov is False:
            out.pop(sig)
            continue
        if not isinstance(ov, dict):
            errors.append(f"{where}.{sig}: must be a mapping like {{P1: 0.8, P0: 0.95}}")
            continue
        levels = {k: v for k, v in ov.items() if k in SEVERITIES}
        if levels:
            out[sig]["levels"] = levels
        if "for" in ov:
            out[sig]["for"] = ov["for"] if isinstance(ov["for"], dict) else {k: ov["for"] for k in out[sig]["levels"]}
        for k in ov:
            if k not in SEVERITIES and k != "for":
                errors.append(f"{where}.{sig}: unknown key {k!r} (use P0/P1/P2 and for)")
    for sig in out.values():
        for lvl in sig.get("levels", {}):
            if lvl not in SEVERITIES:
                errors.append(f"{where}: level {lvl!r} must be P0/P1/P2")
        if demo:
            sig["for"] = {k: DEMO_FOR for k in sig.get("levels", {})}
    return out


def load_hub(raw: dict[str, Any], base_dir: pathlib.Path) -> Hub:
    errors: list[str] = []
    warnings: list[str] = []
    h = raw.get("hub") or {}
    demo = bool(h.get("demo", False))
    providers_dir = (base_dir / str(h["providers_dir"])) if h.get("providers_dir") else None
    modules = load_modules(providers_dir)
    builtin_maps = load_builtin_mappings()

    from .targets import TARGETS  # registry

    target = str(h.get("target") or "self-hosted")
    if target == "compose":
        warnings.append("hub.target: compose is now self-hosted (v0.6.0): keel-stack no longer generates docker-compose.yml or starts "
                        "containers; see docs/notification-hub-run.md")
        target = "self-hosted"
    if target not in TARGETS:
        errors.append(f"hub.target: unknown target {target!r} (known: {', '.join(sorted(TARGETS))})")

    # mentions + routes
    mentions = {str(k): {str(c): str(i) for c, i in (v or {}).items()} for k, v in (h.get("mentions") or {}).items()}
    routes: dict[str, list[dict[str, Any]]] = {}
    for rname, entries in (h.get("routes") or {}).items():
        if not NAME_RE.match(str(rname)):
            errors.append(f"hub.routes.{rname}: route names use a-z, 0-9, _ and -")
        if not isinstance(entries, list) or not entries:
            errors.append(f"hub.routes.{rname}: must be a non-empty list of channels")
            continue
        routes[str(rname)] = [_route_entry(e or {}, f"hub.routes.{rname}[{i}]", errors, mentions) for i, e in enumerate(entries)]

    # tiers
    tiers: dict[str, dict[str, Any]] = {}
    for sev in SEVERITIES:
        t = {**DEFAULT_TIERS[sev], **((h.get("tiers") or {}).get(sev) or {})}
        tiers[sev] = t
        if t["route"] not in routes:
            errors.append(f"hub.tiers.{sev}.route: route {t['route']!r} is not defined in hub.routes")
        for m in t.get("mention") or []:
            if m not in mentions:
                errors.append(f"hub.tiers.{sev}.mention: {m!r} is not defined in hub.mentions")
        esc = t.get("escalate")
        if esc:
            entry = _route_entry(esc, f"hub.tiers.{sev}.escalate", errors, mentions)
            t["escalate_entry"] = entry
        try:
            ingest.parse_duration(t.get("repeat"))
        except ValueError as exc:
            errors.append(f"hub.tiers.{sev}.repeat: {exc}")
    for t in (h.get("tiers") or {}):
        if t not in SEVERITIES:
            errors.append(f"hub.tiers: unknown severity {t!r} (P0, P1, P2)")

    # apply tier mentions + escalation onto route entries (per channel id)
    for sev, t in tiers.items():
        entries = routes.get(t["route"], [])
        for e in entries:
            names = list(e.pop("mention_names", []) or []) + list(t.get("mention") or [])
            ids = [mentions[n][e["channel"]] for n in names if n in mentions and e["channel"] in mentions[n]]
            if ids:
                e["mention"] = ids
        if t.get("escalate_entry"):
            routes[t["route"]] = entries + [t["escalate_entry"]]
    for entries in routes.values():
        for e in entries:
            e.pop("mention_names", None)

    # digest
    d = (tiers["P2"].get("digest") or {})
    digest = {
        "mode": str(d.get("mode") or "relay"),
        "at": str(d.get("at") or "09:00"),
        "timezone": str(d.get("timezone") or h.get("timezone") or "UTC"),
        "route": tiers["P2"]["route"],
        "severities": ["P2"],
    }
    if digest["mode"] not in ("relay", "alertmanager"):
        errors.append("hub.tiers.P2.digest.mode: relay or alertmanager")
    if not re.match(r"^\d{1,2}:\d{2}$", digest["at"]):
        errors.append("hub.tiers.P2.digest.at: HH:MM")

    # email sources
    es = h.get("email_ingest", ["http"])
    email_sources = [str(x) for x in (es if isinstance(es, list) else [es])]
    for s in email_sources:
        if s not in ("cloudflare-worker", "http", "imap", "none"):
            errors.append(f"hub.email_ingest: unknown source {s!r} (cloudflare-worker, http, imap, none)")
    imap: dict[str, Any] = {}
    if "imap" in email_sources:
        ic = h.get("imap") or {}
        imap = {"enabled": True, "folder": str(ic.get("folder") or "INBOX"), "port": int(ic.get("port") or 993), "interval_seconds": int(ic.get("interval_seconds") or 60)}
        for key in ("host", "user", "password"):
            if ic.get(key):
                imap[f"{key}_env"] = _ref(ic[key], f"hub.imap.{key}", errors)
            else:
                errors.append(f"hub.imap.{key}: required when email_ingest includes imap (a ${{VAR}} reference)")

    # projects (stack.yml first; health_sources only add missing ones)
    projects: list[Project] = []
    seen: set[str] = set()
    for pname, p in (raw.get("projects") or {}).items():
        p = p or {}
        if not NAME_RE.match(str(pname)):
            errors.append(f"projects.{pname}: names use a-z, 0-9, _ and -")
        tier = str(p.get("tier") or "standard")
        if tier not in TIERS:
            errors.append(f"projects.{pname}.tier: one of {', '.join(TIERS)}")
        hbs = []
        for hb in p.get("heartbeats") or []:
            try:
                ingest.parse_duration(hb.get("max_age"))
                hbs.append({"name": str(hb["name"]), "max_age": str(hb["max_age"])})
            except (KeyError, ValueError, AttributeError) as exc:
                errors.append(f"projects.{pname}.heartbeats: each needs name and max_age ({exc})")
        projects.append(Project(name=str(pname), tier=tier, probes=[str(u) for u in p.get("probes") or []], heartbeats=hbs,
                                aliases=[str(a) for a in p.get("aliases") or []], repos=[str(r) for r in p.get("repos") or []],
                                runbook=str(p.get("runbook") or "")))
        seen.add(str(pname))
    if raw.get("health_sources") and h.get("discover_projects", True):
        try:
            from ..health.model import load_service_health

            services, _errs = load_service_health({"health_sources": raw.get("health_sources"), "services": [], "providers": {}}, base_dir)
            for s in services:
                if s["name"] in seen:
                    continue
                probes = [u for u in ((s.get("probes") or {}).get("readiness"), (s.get("probes") or {}).get("liveness")) if u]
                hbs = [{"name": str(x["name"]), "max_age": str(x["max_age"])} for x in s.get("heartbeats") or [] if x.get("name") and x.get("max_age")]
                errors_cfg = (s.get("providers") or {}).get("errors") or {}
                aliases = [str(errors_cfg["project"])] if isinstance(errors_cfg, dict) and errors_cfg.get("project") else []
                projects.append(Project(name=s["name"], tier=str(s.get("tier") or "standard"), probes=probes[:1], heartbeats=hbs, aliases=aliases,
                                        runbook=str(s.get("runbook") or ""), source="health.yml"))
                seen.add(s["name"])
        except Exception as exc:  # discovery is a supplement; never block the build
            warnings.append(f"health_sources: project discovery skipped ({exc})")
    # a Sentry project slug shared by several discovered services (tag_key setups) names none of them
    slugs = [a for p in projects if p.source == "health.yml" for a in p.aliases]
    for shared in sorted({s for s in slugs if slugs.count(s) > 1}):
        for p in projects:
            if p.source == "health.yml" and shared in p.aliases:
                p.aliases.remove(shared)
        warnings.append(f"health_sources: Sentry project {shared!r} is shared by several services; add it to projects.<name>.aliases to choose one")
    repo_names = [r for p in projects for r in p.repos]
    for dup in sorted({r for r in repo_names if repo_names.count(r) > 1}):
        errors.append(f"repo {dup!r} is listed under more than one project (projects.*.repos)")
    hb_names = [hb["name"] for p in projects for hb in p.heartbeats]
    for dup in sorted({n for n in hb_names if hb_names.count(n) > 1}):
        errors.append(f"heartbeat name {dup!r} is used twice")

    # resources
    resources: list[Resource] = []
    for rname, r in (raw.get("resources") or {}).items():
        r = r or {}
        where = f"resources.{rname}"
        if not NAME_RE.match(str(rname)):
            errors.append(f"{where}: names use a-z, 0-9, _ and -")
        provider = str(r.get("provider") or "")
        delivery = str(r.get("delivery") or "hub")
        if delivery not in ("hub", "native"):
            errors.append(f"{where}.delivery: hub or native")
        module = modules.get(provider)
        if module is None:
            if delivery == "native":
                module = {"provider": provider, "native_notifications": []}
            else:
                errors.append(f"{where}.provider: no provider module {provider!r} (built-in: {', '.join(sorted(modules))}; or set delivery: native)")
                continue
        cred_refs: dict[str, str] = {}
        for key, val in (r.get("credentials") or {}).items():
            cred_refs[str(key)] = _ref(val, f"{where}.credentials.{key}", errors)
        for key, spec in (module.get("credentials") or {}).items():
            if (spec or {}).get("required") and key not in cred_refs and delivery == "hub":
                errors.append(f"{where}.credentials.{key}: required by provider {provider} ({(spec or {}).get('help', '')})")
            if key not in cred_refs and (spec or {}).get("env_name"):
                cred_refs[key] = str(spec["env_name"])
        demo_r = bool(r.get("demo", False)) or (demo and bool(r.get("demo", False)))
        pull_mod = module.get("pull") or {}
        want_pull = delivery == "hub" and bool(pull_mod) and r.get("pull", True) is not False
        if want_pull and not demo_r:
            missing = [k for k, s in (module.get("credentials") or {}).items() if (s or {}).get("required_for") == "pull" and k not in cred_refs]
            if missing:
                warnings.append(f"{where}: no credentials {missing} -> pulling metrics is off; only pushed events (if any) are used")
                want_pull = False
        if want_pull and pull_mod.get("from_resource"):
            if not r.get("url") or not r.get("metrics"):
                errors.append(f"{where}: provider {provider} needs url and metrics")
        id_field = str(module.get("id_field") or "")
        if want_pull and id_field and not r.get(id_field) and not demo_r:
            errors.append(f"{where}.{id_field}: required to pull metrics from {provider}")
        signals = _signal_overrides(pull_mod.get("signals") or {}, r.get("pull") if isinstance(r.get("pull"), dict) else {}, f"{where}.pull", errors, demo) if want_pull else {}
        push_kinds = list((module.get("push") or {}).keys())
        push = [str(x) for x in r.get("push", push_kinds)] if delivery == "hub" else []
        for k in push:
            if k not in (module.get("push") or {}):
                errors.append(f"{where}.push: provider {provider} has no {k!r} input (has: {', '.join(push_kinds) or 'none'})")
        for a in r.get("alerts") or []:
            if not a.get("alert") or not a.get("expr") or str(a.get("severity", "")).upper() not in SEVERITIES:
                errors.append(f"{where}.alerts: each needs alert, expr and severity P0/P1/P2")
        resources.append(Resource(name=str(rname), provider=provider, module=module, spec=r, credentials=cred_refs, signals=signals,
                                  pull=want_pull, push=push, delivery=delivery, used_by=[str(u) for u in r.get("used_by") or []], demo=demo_r))
        for u in r.get("used_by") or []:
            if str(u) not in seen:
                errors.append(f"{where}.used_by: project {u!r} is not declared in projects")

    # mappings: built-in ones used by resources (with credential renames), then team files
    mappings: list[dict[str, Any]] = []
    for r in resources:
        for kind in r.push:
            stem = str((r.module.get("push") or {}).get(kind))
            m = copy.deepcopy(builtin_maps.get(stem) or {})
            if not m:
                errors.append(f"resources.{r.name}: mapping {stem!r} not found")
                continue
            for spec in (m.get("verify") or {}).values():
                for ckey, cspec in (r.module.get("credentials") or {}).items():
                    if (cspec or {}).get("required_for") == "verify" and ckey in r.credentials:
                        spec["secret_env"] = r.credentials[ckey]
            m.pop("examples", None)
            if not any(x.get("provider") == m.get("provider") and x.get("kind") == m.get("kind") and x.get("name") == m.get("name") for x in mappings):
                mappings.append(m)
    for rel in h.get("mappings") or []:
        p = (base_dir / str(rel)).resolve()
        try:
            m = _load_yaml(p)
            m.pop("examples", None)
            mappings.append(m)
        except (OSError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"hub.mappings: {rel}: {exc}")
    names = [m.get("name") for m in mappings if m.get("kind") == "webhook"]
    for dup in sorted({n for n in names if names.count(n) > 1}):
        errors.append(f"webhook mapping name {dup!r} is used twice (/ingest/{dup})")
    for m in mappings:
        errors.extend(ingest.validate_mapping(m))
    if any(m.get("kind") == "email" for m in mappings) and email_sources == ["none"]:
        warnings.append("email mappings are loaded but hub.email_ingest is none: no email will arrive")

    probe_module = modules.get(str(h.get("probe_provider") or PROBE_PROVIDER)) or {}
    probe_signals = _signal_overrides((probe_module.get("pull") or {}).get("signals") or {}, h.get("probe_signals"), "hub.probe_signals", errors, demo)

    endpoints = dict(DEFAULT_ENDPOINTS)
    for k, v in (h.get("endpoints") or {}).items():
        if k not in DEFAULT_ENDPOINTS:
            errors.append(f"hub.endpoints.{k}: unknown (known: {', '.join(sorted(DEFAULT_ENDPOINTS))})")
        elif not re.match(r"^[A-Za-z0-9_.\-\[\]:]+:\d+$", str(v)):
            errors.append(f"hub.endpoints.{k}: use host:port")
        else:
            endpoints[k] = str(v)

    hub = Hub(
        name=str(raw.get("name") or "keel-stack"),
        base_dir=base_dir,
        target=target,
        public_url=str(h.get("public_url") or "").rstrip("/"),
        timezone=str(h.get("timezone") or "UTC"),
        demo=demo,
        tiers=tiers,
        routes=routes,
        digest=digest,
        email_sources=email_sources,
        imap=imap,
        resources=resources,
        projects=projects,
        mappings=mappings,
        probe_module=probe_module,
        probe_signals=probe_signals,
        errors=errors,
        warnings=warnings,
        endpoints=endpoints,
        secrets_dir=str(h.get("secrets_dir") or "/run/secrets").rstrip("/"),
    )
    if target in TARGETS:
        errors.extend(TARGETS[target].config_errors(hub))
    return hub
