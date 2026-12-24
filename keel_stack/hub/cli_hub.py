"""Notification hub commands: build, deploy, doctor (hub), verify (drill), silence, digest."""
from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from ..config import load_raw_yaml, validate_against_schema
from ..credentials import Credentials
from .files import sync_to_disk
from .build import build_files
from .model import SEVERITIES, Hub, load_hub
from .targets import TARGETS

from .. import notify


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
        print(f"error: {cfg_path.name} has no `hub:` block (see docs/notification-hub-quickstart.md)", file=sys.stderr)
        return None
    return cfg_path, raw


def has_hub(config: str) -> bool:
    try:
        return bool(load_raw_yaml(pathlib.Path(config).resolve()).get("hub"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
def cmd_build(args: argparse.Namespace) -> int:
    loaded = _load(args.config)
    if not loaded:
        return 2
    cfg_path, raw = loaded
    hub, files = build_files(raw, cfg_path.parent)
    for w in hub.warnings:
        print(f"warning: {w}", file=sys.stderr)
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
    print(f"  projects: {len(hub.projects)}  resources: {len(hub.resources)}  event mappings: {len(hub.mappings)}  routes: {', '.join(hub.routes)}")
    print(f"  next: mount / merge these files into your running components ({out / 'RUNNING.md'}; docs/notification-hub-run.md)")
    if getattr(args, "reload", False) or hub.admin.get("reload"):
        return reload_components(hub, args)
    return 0


def reload_components(hub: Hub, args: argparse.Namespace) -> int:
    """POST /-/reload to Prometheus, Alertmanager and alert-relay (opt-in: build --reload or hub.admin.reload).
    Prometheus needs --web.enable-lifecycle. The containers must already see the new files (mounts)."""
    ep = Endpoints(hub, args)
    if not ep.reloadable:
        print("reload: skipped (this target's engine is updated by `keel-stack deploy --yes`)")
        return 0
    failed = 0
    for name, url, headers in (("prometheus", ep.prom, {}), ("alertmanager", ep.am, ep.am_headers), ("alert-relay", ep.relay, ep.relay_headers)):
        if not url:
            continue
        code, body = http("POST", f"{url}/-/reload", None, headers)
        ok = code == 200
        failed += 0 if ok else 1
        hint = "" if ok else (" (start Prometheus with --web.enable-lifecycle)" if name == "prometheus" and code in (403, 405) else f" {str(body)[:120]}")
        print(f"  {'✓' if ok else '✗'} reload {name} ({url}): HTTP {code}{hint}")
    return 1 if failed else 0


def cmd_deploy(args: argparse.Namespace) -> int:
    loaded = _load(args.config)
    if not loaded:
        return 2
    cfg_path, raw = loaded
    hub = load_hub(raw, cfg_path.parent)
    if hub.errors:
        for e in hub.errors:
            print(f"error: {e}", file=sys.stderr)
        return 1
    out = out_dir_for(cfg_path)
    target = TARGETS[hub.target]
    if not target.uploads:
        return target.deploy(hub, out, bool(args.yes))
    if not (out / "relay/config.json").is_file():
        print(f"error: {out} is empty; run `keel-stack build` first", file=sys.stderr)
        return 1
    if sync_to_disk(build_files(raw, cfg_path.parent)[1], out, check_only=True)["updated"]:
        print("error: generated/hub is out of date; run `keel-stack build` again", file=sys.stderr)
        return 1
    return TARGETS[hub.target].deploy(hub, out, bool(args.yes))


# ---------------------------------------------------------------------------
# HTTP helpers for the running hub
# ---------------------------------------------------------------------------
class Endpoints:
    def __init__(self, hub: Hub, args: argparse.Namespace) -> None:
        env = Credentials(None, hub.base_dir)
        self.env = env
        api = TARGETS[hub.target].api(hub, env)
        admin = hub.admin
        self.am = (getattr(args, "alertmanager_url", None) or admin.get("alertmanager_url") or api["alertmanager"]).rstrip("/")
        self.am_ready = str(api.get("alertmanager_ready") or "/-/ready")
        self.prom = (getattr(args, "prometheus_url", None) or (admin.get("prometheus_url") if api["prometheus"] else "") or api["prometheus"] or "").rstrip("/")
        self.relay = (getattr(args, "relay_url", None) or admin.get("relay_url") or "http://127.0.0.1:9095").rstrip("/")
        self.reloadable = bool(api.get("reloadable", True))
        self.am_headers: dict[str, str] = dict(api.get("alertmanager_headers") or {})
        tok = env.env_value(hub.relay_token_env)
        self.relay_headers = {"Authorization": f"Bearer {tok}"} if tok else {}


def http(method: str, url: str, body: Any = None, headers: dict[str, str] | None = None, timeout: float = 10) -> tuple[int, Any]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            code = r.getcode()
    except urllib.error.HTTPError as e:
        raw, code = e.read().decode("utf-8", "replace"), e.code
    except Exception as exc:
        return 0, str(exc)
    try:
        return code, json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return code, raw


def _iso(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _split_matchers(body: str) -> list[str]:
    out, cur, quoted, esc = [], "", False, False
    for ch in body:
        if esc:
            cur += ch
            esc = False
            continue
        if ch == "\\":
            cur += ch
            esc = True
            continue
        if ch == '"':
            quoted = not quoted
        if ch == "," and not quoted:
            out.append(cur)
            cur = ""
            continue
        cur += ch
    if cur:
        out.append(cur)
    return [m for m in out if m]


def normalize_promql(expr: Any) -> str:
    """Whitespace-free PromQL with label matchers sorted, the way Prometheus reports loaded rules."""
    import re

    text = "".join(str(expr or "").split())
    return re.sub(r"\{([^{}]*)\}", lambda m: "{" + ",".join(sorted(_split_matchers(m.group(1)))) + "}", text)


_DUR_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800, "y": 31536000}


def _dur_seconds(v: Any) -> Any:
    import re

    if not isinstance(v, str) or not re.fullmatch(r"(\d+(ms|[smhdwy]))+", v):
        return v
    return sum(int(n) * _DUR_UNITS[u] for n, u in re.findall(r"(\d+)(ms|[smhdwy])", v))


def _norm_am(node: Any) -> Any:
    """Alertmanager reports its config normalized (24h -> 1d, sorted matchers, explicit continue: false)."""
    if isinstance(node, dict):
        out = {}
        for k, v in node.items():
            if k == "continue" and v is False:
                continue
            if k in ("matchers", "source_matchers", "target_matchers", "equal", "group_by") and isinstance(v, list):
                out[k] = sorted(str(x).replace(" ", "") for x in v)
            elif k == "routes":
                out[k] = [_norm_am(x) for x in v or []]
            else:
                out[k] = _dur_seconds(v) if k.endswith(("_wait", "_interval")) else v
        return out
    return node


def _route_in_tree(want: dict[str, Any], node: dict[str, Any]) -> bool:
    if all(node.get(k) == v for k, v in want.items() if k != "routes"):
        return True
    return any(_route_in_tree(want, child) for child in node.get("routes") or [])


def consistency(hub: Hub, ep: Endpoints, out: pathlib.Path, comp: dict[str, bool]) -> list[dict[str, Any]]:
    """Do the running components use the configs in generated/hub? (rules loaded, routes merged, relay config current)."""
    import hashlib

    import yaml

    res: list[dict[str, Any]] = []
    rules_file = out / "prometheus/rules/hub.rules.yml"
    if not rules_file.is_file():
        return [{"component": "generated/hub", "ok": False, "detail": "not built: run keel-stack build"}]
    norm = normalize_promql

    want_rules = {(g["name"], r["alert"], norm(r["expr"])) for g in yaml.safe_load(rules_file.read_text())["groups"] for r in g["rules"]}
    if ep.prom and comp.get("prometheus"):
        code, body = http("GET", f"{ep.prom}/api/v1/rules")
        have = set()
        if code == 200 and isinstance(body, dict):
            for g in (body.get("data") or {}).get("groups") or []:
                for r in g.get("rules") or []:
                    if r.get("type") == "alerting":
                        have.add((g.get("name"), r.get("name"), norm(r.get("query"))))
        missing = {w for w in want_rules if w not in have}
        res.append({"component": "prometheus", "ok": not missing,
                    "detail": f"{len(want_rules)} hub rules loaded" if not missing else f"{len(missing)}/{len(want_rules)} hub rules not loaded or different (mount rules/, then reload)"})
        prom_file = out / "prometheus/prometheus.yml"
        if prom_file.is_file():
            want_jobs = {j["job_name"] for j in yaml.safe_load(prom_file.read_text()).get("scrape_configs") or []}
            code, body = http("GET", f"{ep.prom}/api/v1/status/config")
            loaded = yaml.safe_load((body.get("data") or {}).get("yaml") or "{}") if code == 200 and isinstance(body, dict) else {}
            have_jobs = {j.get("job_name") for j in (loaded or {}).get("scrape_configs") or []}
            miss = sorted(want_jobs - have_jobs)
            res.append({"component": "prometheus scrape", "ok": not miss, "detail": "all hub scrape jobs configured" if not miss else f"missing jobs: {', '.join(miss)}"})
    am_file = out / "alertmanager/alertmanager.yml"
    if am_file.is_file() and comp.get("alertmanager"):
        want = yaml.safe_load(am_file.read_text())
        code, body = http("GET", f"{ep.am}/api/v2/status", headers=ep.am_headers)
        loaded = yaml.safe_load(((body.get("config") or {}).get("original")) or "{}") if code == 200 and isinstance(body, dict) else {}
        loaded = loaded or {}
        have_recv = {r.get("name") for r in loaded.get("receivers") or []}
        miss_recv = sorted({r["name"] for r in want.get("receivers") or []} - have_recv)
        loaded_tree = _norm_am(loaded.get("route") or {})
        miss_routes = [r.get("receiver") for r in want["route"].get("routes") or [] if not _route_in_tree(_norm_am(r), loaded_tree)]
        have_inhibit = [_norm_am(i) for i in loaded.get("inhibit_rules") or []]
        miss_inhibit = sum(1 for i in want.get("inhibit_rules") or [] if _norm_am(i) not in have_inhibit)
        ok = not (miss_recv or miss_routes or miss_inhibit)
        detail = "routes, receivers and inhibit rules match" if ok else (
            f"missing receivers {miss_recv or '-'}, routes {miss_routes or '-'}, {miss_inhibit} inhibit rule(s) (merge alertmanager.yml, then reload)")
        res.append({"component": "alertmanager", "ok": ok, "detail": detail})
    relay_file = out / "relay/config.json"
    if relay_file.is_file() and comp.get("alert-relay"):
        code, body = http("GET", f"{ep.relay}/healthz")
        want_sha = hashlib.sha256(relay_file.read_bytes()).hexdigest()
        have_sha = (body or {}).get("config_sha256") if isinstance(body, dict) else ""
        ok = have_sha == want_sha
        res.append({"component": "alert-relay", "ok": ok, "detail": "running the current relay/config.json" if ok else
                    ("an older relay image (no config_sha256)" if not have_sha else "running a different relay/config.json (mount the new one, then reload or restart)")})
    return res


def relay_counts(ep: Endpoints) -> dict[str, float]:
    code, text = http("GET", f"{ep.relay}/metrics")
    out: dict[str, float] = {}
    if code == 200 and isinstance(text, str):
        for line in text.splitlines():
            if line and not line.startswith("#") and " " in line:
                k, _, v = line.rpartition(" ")
                try:
                    out[k] = float(v)
                except ValueError:
                    pass
    return out


# ---------------------------------------------------------------------------
# doctor (hub)
# ---------------------------------------------------------------------------
def hub_doctor(args: argparse.Namespace) -> int:
    loaded = _load(args.config)
    if not loaded:
        return 2
    cfg_path, raw = loaded
    hub = load_hub(raw, cfg_path.parent)
    if hub.errors:
        for e in hub.errors:
            print(f"error: {e}", file=sys.stderr)
        return 2
    ep = Endpoints(hub, args)
    env = {k: ep.env.env_value(k) for k in hub.env_vars() + ["TELEGRAM_API_URL"]}
    problems: list[str] = []
    report: dict[str, Any] = {"hub": hub.name, "target": hub.target, "exits": [], "sources": [], "components": {}, "warnings": hub.warnings}

    # exits per severity
    for sev in SEVERITIES:
        route = hub.tiers[sev]["route"]
        chans = []
        for e in hub.routes.get(route, []):
            errs = notify.get_channel(e["channel"]).config_errors(e, env)
            chans.append({"channel": e["channel"], "ok": not errs, "problems": errs})
            problems += [f"{sev} ({route}): {x}" for x in errs]
        extra = f"每日 {hub.digest['at']} {hub.digest['timezone']} 汇总（{hub.digest['mode']}）" if sev == "P2" else f"未恢复每 {hub.tiers[sev].get('repeat')} 重复"
        report["exits"].append({"severity": sev, "route": route, "channels": chans, "note": extra, "ok": any(c["ok"] for c in chans)})
        if not any(c["ok"] for c in chans):
            problems.append(f"{sev}: no working exit")

    live = not args.offline
    targets: dict[str, str] = {}
    counts: dict[str, float] = {}
    if live:
        comp = report["components"]
        comp["alert-relay"] = http("GET", f"{ep.relay}/healthz")[0] == 200
        comp["alertmanager"] = http("GET", f"{ep.am}{ep.am_ready}", headers=ep.am_headers)[0] == 200
        if ep.prom:
            code, body = http("GET", f"{ep.prom}/api/v1/targets")
            comp["prometheus"] = code == 200
            if code == 200 and isinstance(body, dict):
                for t in (body.get("data") or {}).get("activeTargets") or []:
                    key = (t.get("labels") or {}).get("resource") or (t.get("labels") or {}).get("job")
                    if key:
                        health = str(t.get("health") or "unknown")
                        prev = targets.get(key)
                        if prev == "down" or health == "down":
                            targets[key] = "down"
                        elif health == "unknown" or prev == "pending":
                            targets[key] = "pending"
                        else:
                            targets[key] = "up"
        counts = relay_counts(ep) if comp["alert-relay"] else {}
        for k, ok in comp.items():
            if not ok:
                problems.append(f"{k} is not reachable")
        report["consistency"] = consistency(hub, ep, out_dir_for(cfg_path), comp)
        problems += [f"{c['component']}: {c['detail']}" for c in report["consistency"] if c["ok"] is False]

    def ingest_count(mapping: str) -> int:
        return int(sum(v for k, v in counts.items() if k.startswith("keel_hub_ingest_total") and f'mapping="{mapping}"' in k and 'result="accepted"' in k))

    for r in hub.resources:
        row: dict[str, Any] = {"name": r.name, "provider": r.provider, "used_by": r.used_by}
        if r.delivery == "native":
            row["status"] = "native"
            row["detail"] = "服务商自带通知（不经过中枢）"
        else:
            parts = []
            if r.pull:
                st = targets.get(r.name, "unknown") if live and ep.prom else "configured"
                parts.append(f"拉：{', '.join(r.signals) or 'custom'} [{st}]")
                if st == "down":
                    problems.append(f"{r.name}: metrics target is down")
            elif (r.module.get("pull") or {}):
                parts.append("拉：关闭（缺凭据）")
            for kind in r.push:
                mapping = f"{(r.module.get('push') or {}).get(kind, '').split('.')[0]}.{'webhook' if kind == 'webhook' else 'email'}"
                where = f"/ingest/{(r.module.get('push') or {}).get(kind, '').split('.')[0]}" if kind == "webhook" else "/ingest/email"
                seen = f"，已收到 {ingest_count(mapping)} 次" if live else ""
                parts.append(f"推：{kind} → {where}{seen}")
            if not parts:
                parts.append("未接入：既没有拉也没有推")
                problems.append(f"{r.name}: nothing wired")
            row["status"] = "hub"
            row["detail"] = "；".join(parts)
        report["sources"].append(row)
    for p in hub.projects:
        detail = f"拨测 {len(p.probes)} 个，心跳 {len(p.heartbeats)} 个（tier {p.tier}，来源 {p.source}）"
        if not p.probes and not p.heartbeats and not any(p.name in r.used_by for r in hub.resources):
            detail += "；没有任何通知来源"
            problems.append(f"project {p.name}: nothing watches it")
        report["sources"].append({"name": p.name, "provider": "project", "status": "project", "detail": detail})
    report["problems"] = problems

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"通知中枢 {hub.name}（target {hub.target}）")
        print("\n每级告警的出口")
        for x in report["exits"]:
            mark = "✅" if x["ok"] else "❌"
            chans = ", ".join(f"{c['channel']}{'' if c['ok'] else '（' + '; '.join(c['problems']) + '）'}" for c in x["channels"])
            print(f"  {mark} {x['severity']} → {x['route']}: {chans} — {x['note']}")
        print("\n项目与服务商")
        for s in report["sources"]:
            print(f"  - {s['name']} ({s['provider']}): {s['detail']}")
        if live:
            print("\n组件: " + "  ".join(f"{'✅' if ok else '❌'} {k}" for k, ok in report["components"].items()))
            for c in report.get("consistency") or []:
                print(f"  {'✅' if c['ok'] else '❌'} {c['component']}: {c['detail']}")
        for w in hub.warnings:
            print(f"  ⚠ {w}")
        print("\n" + ("没有问题。" if not problems else "需要处理：\n" + "\n".join(f"  ❌ {p}" for p in problems)))
    return 1 if (problems and args.fail_on) else 0


# ---------------------------------------------------------------------------
# verify (drill): one test alert per severity through Alertmanager -> relay -> channel
# ---------------------------------------------------------------------------
def hub_verify(args: argparse.Namespace) -> int:
    loaded = _load(args.config)
    if not loaded:
        return 2
    cfg_path, raw = loaded
    hub = load_hub(raw, cfg_path.parent)
    if hub.errors:
        for e in hub.errors:
            print(f"error: {e}", file=sys.stderr)
        return 2
    ep = Endpoints(hub, args)
    sevs = [s.strip().upper() for s in (args.severity or "P0,P1,P2").split(",") if s.strip()]
    print(f"演练：向 Alertmanager ({ep.am}) 发送测试告警 KeelStackDrill，确认 relay 送达每一级的出口。")
    for s in sevs:
        print(f"  {s} → {hub.tiers[s]['route']} ({', '.join(e['channel'] for e in hub.routes.get(hub.tiers[s]['route'], []))})"
              + ("，进入每日汇总，--flush-digest 立即发送" if s == "P2" and hub.digest["mode"] == "relay" else ""))
    if not args.yes:
        print("dry-run: add --yes to send the test alerts")
        return 0
    failed = 0
    run_id = str(int(time.time()))
    for sev in sevs:
        route = hub.tiers[sev]["route"]
        key = f'keel_alert_relay_deliveries_total{{route="{route}",severity="{sev}",status="delivered"}}'
        before = relay_counts(ep).get(key, 0)
        now = time.time()
        alert = {"labels": {"alertname": "KeelStackDrill", "severity": sev, "signal": "drill", "project": "drill", "drill": run_id},
                 "annotations": {"title": f"演练：{sev} 告警出口测试", "summary": f"演练：{sev} 告警出口测试（keel-stack verify）"},
                 "startsAt": _iso(now), "endsAt": _iso(now + 600)}
        code, body = http("POST", f"{ep.am}/api/v2/alerts", [alert], ep.am_headers)
        if code != 200:
            print(f"  ❌ {sev}: Alertmanager refused the alert (HTTP {code}: {str(body)[:200]})")
            failed += 1
            continue
        ok = False
        if sev == "P2" and hub.digest["mode"] == "relay":
            deadline = time.time() + args.timeout
            while time.time() < deadline and not ok:
                c, d = http("GET", f"{ep.relay}/digest", headers=ep.relay_headers)
                ok = c == 200 and any((x.get("labels") or {}).get("drill") == run_id for x in (d.get("firing") or []))
                if not ok:
                    time.sleep(3)
            if ok and args.flush_digest:
                c, d = http("POST", f"{ep.relay}/digest/flush", {}, ep.relay_headers)
                ok = c == 200 and bool(d.get("delivered"))
            print(f"  {'✅' if ok else '❌'} P2: {'已进入汇总缓冲' + ('并已发送汇总' if args.flush_digest else '') if ok else '没有进入 relay 的汇总缓冲'}")
        elif sev == "P2":
            print("  ⏳ P2: digest mode alertmanager — the card arrives after group_wait (about 10 minutes)")
            ok = True
        else:
            deadline = time.time() + args.timeout
            while time.time() < deadline:
                if relay_counts(ep).get(key, 0) > before:
                    ok = True
                    break
                time.sleep(3)
            print(f"  {'✅' if ok else '❌'} {sev}: {'relay 已送达 ' + route if ok else f'{args.timeout:.0f}s 内没有送达（看 relay 日志）'}")
        failed += 0 if ok else 1
        if not args.keep:
            alert["endsAt"] = _iso(time.time())
            http("POST", f"{ep.am}/api/v2/alerts", [alert], ep.am_headers)
    print("请到群里确认卡片（以及随后的恢复卡片）。" if not failed else f"{failed} 级没有送达。")
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# silence
# ---------------------------------------------------------------------------
def parse_matchers(items: list[str]) -> list[dict[str, Any]]:
    out = []
    for item in items:
        for op, regex, equal in (("!~", True, False), ("=~", True, True), ("!=", False, False), ("=", False, True)):
            if op in item:
                name, _, value = item.partition(op)
                out.append({"name": name.strip(), "value": value.strip().strip('"'), "isRegex": regex, "isEqual": equal})
                break
        else:
            raise ValueError(f"matcher {item!r}: use name=value, name!=value, name=~regex or name!~regex")
    return out


def cmd_silence(args: argparse.Namespace) -> int:
    loaded = _load(args.config)
    if not loaded:
        return 2
    cfg_path, raw = loaded
    hub = load_hub(raw, cfg_path.parent)
    ep = Endpoints(hub, args)
    if args.action == "add":
        try:
            matchers = parse_matchers(args.matchers)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if not matchers:
            print("error: give at least one matcher, e.g. alertname=SupabaseDiskUsageHigh resource=supabase-main", file=sys.stderr)
            return 2
        from ..ingest import parse_duration

        now = time.time()
        body = {"matchers": matchers, "startsAt": _iso(now), "endsAt": _iso(now + parse_duration(args.duration)),
                "createdBy": args.author, "comment": args.comment or "silenced with keel-stack"}
        code, out = http("POST", f"{ep.am}/api/v2/silences", body, ep.am_headers)
        if code != 200:
            print(f"error: Alertmanager HTTP {code}: {out}", file=sys.stderr)
            return 1
        print(f"silenced for {args.duration}: id {out.get('silenceID')}")
        return 0
    if args.action == "list":
        code, out = http("GET", f"{ep.am}/api/v2/silences", headers=ep.am_headers)
        if code != 200:
            print(f"error: Alertmanager HTTP {code}: {out}", file=sys.stderr)
            return 1
        active = [s for s in out if (s.get("status") or {}).get("state") == "active"]
        if not active:
            print("no active silences")
        for s in active:
            m = " ".join(f"{x['name']}{'=~' if x.get('isRegex') else '='}{x['value']}" for x in s.get("matchers") or [])
            print(f"{s['id']}  until {s.get('endsAt')}  {m}  — {s.get('comment', '')} ({s.get('createdBy', '')})")
        return 0
    code, out = http("DELETE", f"{ep.am}/api/v2/silence/{urllib.parse.quote(args.id or '')}", headers=ep.am_headers)
    if code != 200:
        print(f"error: Alertmanager HTTP {code}: {out}", file=sys.stderr)
        return 1
    print(f"expired {args.id}")
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    loaded = _load(args.config)
    if not loaded:
        return 2
    cfg_path, raw = loaded
    hub = load_hub(raw, cfg_path.parent)
    ep = Endpoints(hub, args)
    if args.action == "flush":
        code, out = http("POST", f"{ep.relay}/digest/flush", {}, ep.relay_headers)
    else:
        code, out = http("GET", f"{ep.relay}/digest", headers=ep.relay_headers)
    print(json.dumps(out, ensure_ascii=False, indent=2) if isinstance(out, (dict, list)) else out)
    return 0 if code == 200 else 1


def add_endpoint_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--alertmanager-url", help="Alertmanager API (default http://127.0.0.1:9093; Grafana Cloud: $GRAFANA_CLOUD_AM_URL/alertmanager)")
    p.add_argument("--prometheus-url", help="Prometheus API (default http://127.0.0.1:9090)")
    p.add_argument("--relay-url", help="alert-relay (default http://127.0.0.1:9095)")


def register(sub: Any) -> None:
    p = sub.add_parser("build", help="Notification hub: generate native configs for your Prometheus, Alertmanager, exporters and alert-relay into generated/hub/")
    p.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p.add_argument("--out", help="Output directory (default: generated/hub next to stack.yml)")
    p.add_argument("--check", action="store_true", help="Exit 1 if the output is out of date (CI)")
    p.add_argument("--reload", action="store_true", help="After writing, POST /-/reload to Prometheus, Alertmanager and alert-relay (hub.admin URLs)")
    add_endpoint_args(p)
    p.set_defaults(func=cmd_build)

    p = sub.add_parser("deploy", help="Notification hub, grafana-cloud target: upload rules + Alertmanager config (dry-run unless --yes). keel-stack does not start containers")
    p.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    p.add_argument("--yes", action="store_true", help="Actually start / upload")
    p.set_defaults(func=cmd_deploy)

    p = sub.add_parser("silence", help="Notification hub: add / list / expire Alertmanager silences")
    p.add_argument("action", choices=["add", "list", "expire"])
    p.add_argument("matchers", nargs="*", help="add: name=value matchers (=, !=, =~, !~); expire: the silence id")
    p.add_argument("--for", dest="duration", default="2h", help="add: how long (default 2h; e.g. 30m, 1d)")
    p.add_argument("--comment", help="add: why")
    p.add_argument("--author", default="keel-stack", help="add: who (default keel-stack)")
    p.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    add_endpoint_args(p)
    p.set_defaults(func=lambda a: cmd_silence(_silence_args(a)))

    p = sub.add_parser("digest", help="Notification hub: show the buffered P2 alerts, or send the digest now")
    p.add_argument("action", choices=["show", "flush"])
    p.add_argument("--config", default="stack.yml", help="Path to stack.yml")
    add_endpoint_args(p)
    p.set_defaults(func=cmd_digest)


def _silence_args(a: argparse.Namespace) -> argparse.Namespace:
    if a.action == "expire":
        a.id = a.matchers[0] if a.matchers else ""
    return a
