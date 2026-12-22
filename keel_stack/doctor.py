"""`keel-stack doctor`: the service-health checkup sheet.

For every managed service and every capability it reports one status:

- ok          connected (verified via the provider API, or by config for the
              self-hosted option)
- partial     some of it is connected; next steps say what is missing
- missing     not connected / not declared
- unverified  declared, but no credentials to check it; declaration only
- n/a         not applicable (e.g. heartbeat when no heartbeats are declared)

and the onboarding level actually reached (L0-L3). Provider APIs are only read
here; nothing is created or changed.
"""
from __future__ import annotations

import datetime
import json
import pathlib
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any

from .health.model import CAPABILITIES, LEVELS, load_service_health, origin_label, render_source_lines, required_capabilities, sentry_tag, source_report
from .vendors import betterstack, feishu, sentry
from .vendors.http import VendorError

STATUS_ORDER = ("ok", "n/a", "unverified", "partial", "missing")
STATUS_LABEL = {
    "ok": "✅ 已接好",
    "partial": "🟡 部分接好",
    "missing": "❌ 没接",
    "unverified": "⚪ 未核实",
    "n/a": "➖ 不适用",
}
SENTRY_TOKEN_HINT = "SENTRY_AUTH_TOKEN=<Sentry → Settings → Auth Tokens（权限 project:read, project:write, org:read；要自动建项目再加 team:read）>"
SENTRY_ORG_HINT = "SENTRY_ORG=<组织 slug>（也可以写在 stack.yml 的 providers.errors.organization）"
CAP_LABEL = {
    "uptime": "拨测 uptime",
    "notify": "告警通知 notify",
    "errors": "错误上报 errors",
    "heartbeat": "心跳 heartbeat",
    "deploy_markers": "部署标记 deploy_markers",
}


@dataclass
class Check:
    name: str
    ok: bool | None  # None = not checked (manual / no credentials)
    detail: str = ""


@dataclass
class CapResult:
    capability: str
    provider: str | None
    source: str
    required: bool
    status: str = "missing"
    verified: bool = False
    summary: str = ""
    checks: list[Check] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)


class Clients:
    """Lazily built provider clients shared across services (one API listing per run)."""

    def __init__(self, offline: bool = False) -> None:
        self.offline = offline
        self._bs: betterstack.BetterStackClient | None = None
        self._sentry: dict[str, sentry.SentryClient] = {}

    def betterstack(self) -> betterstack.BetterStackClient | None:
        if self.offline:
            return None
        base, token = betterstack.credentials()
        if not token:
            return None
        if self._bs is None:
            self._bs = betterstack.BetterStackClient(base, token)
        return self._bs

    def sentry(self, org: str) -> sentry.SentryClient | None:
        if self.offline:
            return None
        base, token, org = sentry.credentials(org)
        if not token or not org:
            return None
        if org not in self._sentry:
            self._sentry[org] = sentry.SentryClient(base, token, org)
        return self._sentry[org]


def _no_creds(res: CapResult, what: str, env_hint: list[str], offline: bool) -> CapResult:
    res.status = "unverified"
    res.summary = "只看了声明，未调用服务商 API" + ("（--offline）" if offline else f"：缺少 {what}")
    if not offline:
        res.next_steps.extend(f"export {e}" for e in env_hint)
    return res


def _check_uptime(svc: dict[str, Any], eff: dict[str, Any], res: CapResult, clients: Clients) -> CapResult:
    probes = svc["probes"]
    if not probes and svc["kind"] != "api":
        res.status, res.summary = "n/a", f"kind {svc['kind']}：没有 HTTP 端口，用心跳判断是否活着"
        return res
    if not probes:
        res.summary = "没有声明探针地址"
        res.next_steps.append("在 health.yml 的 probes.readiness（或 liveness）写上 /healthz 地址")
        if svc["heartbeats"]:
            res.next_steps.append("如果这是没有 HTTP 端口的后台程序：在 health.yml 写 kind: worker（或 cron），改用心跳判断是否活着")
        return res
    if res.provider == "keel-stack":
        ok = (eff.get("probes") or {}).get("provider") == "blackbox"
        res.status, res.verified = ("ok", True) if ok else ("missing", False)
        res.summary = f"自建 Blackbox 拨测 {len(probes)} 个探针" if ok else "stack.yml 里 probes.provider 不是 blackbox"
        return res
    client = clients.betterstack()
    if client is None:
        return _no_creds(res, "BETTERSTACK_API_TOKEN", ["BETTERSTACK_API_TOKEN=<Better Stack → Settings → API tokens>"], clients.offline)
    covered = 0
    for kind, url in sorted(probes.items()):
        m = client.covering_monitor(url)
        paused = bool(m and (m.get("attributes") or {}).get("paused"))
        good = bool(m) and not paused
        covered += good
        detail = "已有监控" if good else ("监控已暂停" if paused else "没有监控覆盖")
        res.checks.append(Check(f"{kind} {url}", good, detail))
        if not good:
            res.next_steps.append(f"在 Better Stack 新建 HTTP 监控：{url}" if not m else f"在 Better Stack 恢复（unpause）监控：{url}")
    res.verified = True
    res.status = "ok" if covered == len(probes) else ("partial" if covered else "missing")
    res.summary = f"{covered}/{len(probes)} 个探针已被 Better Stack 监控覆盖"
    res.checks.append(Check("Better Stack 告警发到飞书", None, "第一版不自动核实：请在 Better Stack 的 escalation policy 里确认已接飞书（或运行 keel-stack verify --capability uptime --yes）"))
    return res


def _check_notify(svc: dict[str, Any], eff: dict[str, Any], res: CapResult, prov_cfg: dict[str, Any]) -> CapResult:
    route = str(prov_cfg.get("route") or "p0_prod")
    env_var, url = feishu.route_webhook(eff, route)
    if res.provider == "feishu":
        if not url:
            res.summary = f"路由 {route} 没有配置飞书 webhook"
            res.next_steps.append(f"export {env_var}=<飞书群机器人 webhook 地址>（可选 FEISHU_SIGN_SECRET=<签名密钥>）")
            return res
        if not feishu.is_feishu_webhook(url):
            res.status, res.verified = "partial", True
            res.summary = f"{env_var} 已设置，但看起来不是飞书机器人 webhook"
            res.next_steps.append(f"把 {env_var} 换成 https://open.feishu.cn/open-apis/bot/v2/hook/... 形式的地址")
            return res
        res.status, res.verified = "ok", True
        res.summary = f"路由 {route} 已配置飞书 webhook（{env_var}）"
        res.checks.append(Check("真实送达", None, "运行 keel-stack verify --capability notify --yes 发一条测试卡片"))
        return res
    # slack / pagerduty / webhook: declaration only in v1
    if url:
        res.status, res.verified = "ok", False
        res.summary = f"{res.provider}：{env_var} 已设置（第一版只看配置）"
    else:
        res.summary = f"{res.provider}：{env_var} 未设置"
        res.next_steps.append(f"export {env_var}=<{res.provider} webhook>")
    return res


def _check_errors(svc: dict[str, Any], eff: dict[str, Any], res: CapResult, clients: Clients, prov_cfg: dict[str, Any], notify_cfg: dict[str, Any]) -> CapResult:
    if res.provider == "keel-stack":
        ok = (eff.get("errors") or {}).get("provider") == "glitchtip"
        res.status, res.verified = ("ok", True) if ok else ("missing", False)
        res.summary = "自建 GlitchTip" if ok else "stack.yml 里 errors.provider 不是 glitchtip"
        return res
    slug = str(prov_cfg.get("project") or svc["name"])
    client = clients.sentry(str(prov_cfg.get("organization") or ""))
    if client is None:
        return _no_creds(res, "SENTRY_AUTH_TOKEN / SENTRY_ORG", [SENTRY_TOKEN_HINT, SENTRY_ORG_HINT], clients.offline)
    res.verified = True
    tag = sentry_tag(svc)
    proj = client.project(slug)
    if not proj:
        res.summary = f"Sentry 项目 {client.org}/{slug} 不存在"
        res.next_steps.append(f"keel-stack plan --service {svc['name']} 看计划，keel-stack apply --service {svc['name']} 执行")
        return res
    res.checks.append(Check("项目存在", True, f"{client.org}/{slug}"))
    keys_ok = any(k.get("isActive", True) for k in client.keys(slug))
    res.checks.append(Check("有可用的 DSN", keys_ok, "" if keys_ok else "项目没有启用的 Client Key"))
    if tag:
        received = tag[1] in client.tag_values(slug, tag[0])
        res.checks.append(Check(f"应用已上报过错误（tag {tag[0]}={tag[1]}）", received, "" if received else f"项目里还没有带 {tag[0]}={tag[1]} 的事件"))
    else:
        received = bool(proj.get("firstEvent"))
        res.checks.append(Check("应用已上报过错误", received, "" if received else "还没收到过任何事件"))
    relay = str(notify_cfg.get("relay_url") or "")
    plugin_ok, rule_ok, urls = sentry.alert_path_status(client, slug, relay, tag)
    res.checks.append(Check("Webhook 指向 alert-relay", plugin_ok, urls if relay else "未设置 providers.notify.relay_url"))
    res.checks.append(Check("新 issue 告警规则（发往 webhook）" + (f"，只看 {tag[0]}={tag[1]}" if tag else ""), rule_ok, ""))
    problems = [c for c in res.checks if c.ok is False]
    if not problems:
        res.status, res.summary = "ok", "Sentry 项目、DSN、告警规则 → 飞书全部就绪"
        res.checks.append(Check("真实送达", None, "运行 keel-stack verify --capability errors --yes 端到端验证"))
        return res
    res.status = "partial"
    res.summary = "Sentry 项目存在；" + "、".join(c.name for c in problems) + " 未完成"
    if not relay:
        res.next_steps.append("在 stack.yml providers.notify.relay_url 写上 alert-relay 的公网地址（Sentry 要能访问到）")
    if not plugin_ok or not rule_ok:
        res.next_steps.append(f"keel-stack apply --service {svc['name']}（会先显示计划并要求确认）")
    if not keys_ok:
        res.next_steps.append(f"在 Sentry 项目 {slug} → Client Keys 里启用一个 DSN")
    if not received:
        if tag:
            res.next_steps.append(f"在应用里设置 SENTRY_DSN，并让每个事件带上 tag {tag[0]}={tag[1]}（例如 Sentry SDK 的 server_name 或 initial scope tags），部署后再跑 doctor")
        else:
            res.next_steps.append("在应用里设置 SENTRY_DSN（starters/ 已内置 Sentry SDK），部署后再跑 doctor")
    return res


def _check_heartbeat(svc: dict[str, Any], eff: dict[str, Any], res: CapResult, clients: Clients) -> CapResult:
    beats = svc["heartbeats"]
    if not beats:
        res.status, res.summary = "n/a", "没有声明 heartbeats，不需要"
        return res
    if res.provider == "keel-stack":
        ok = bool((eff.get("collectors") or {}).get("cron_heartbeat"))
        res.status, res.verified = ("ok", True) if ok else ("missing", False)
        res.summary = "自建心跳指标告警" if ok else "stack.yml 里 collectors.cron_heartbeat 没打开"
        return res
    client = clients.betterstack()
    if client is None:
        return _no_creds(res, "BETTERSTACK_API_TOKEN", ["BETTERSTACK_API_TOKEN=<Better Stack → Settings → API tokens>"], clients.offline)
    found = 0
    for hb in beats:
        h = client.heartbeat_named(hb["name"])
        paused = bool(h and (h.get("attributes") or {}).get("paused"))
        good = bool(h) and not paused
        found += good
        res.checks.append(Check(hb["name"], good, "已存在" if good else ("已暂停" if paused else "不存在")))
        if not good:
            res.next_steps.append(f"在 Better Stack 新建心跳 {hb['name']}（周期 {hb['max_age']}），把它的 URL 加到任务成功后的 curl 里")
    res.verified = True
    res.status = "ok" if found == len(beats) else ("partial" if found else "missing")
    res.summary = f"{found}/{len(beats)} 个心跳已在 Better Stack 建好"
    return res


def _check_deploy_markers(svc: dict[str, Any], eff: dict[str, Any], res: CapResult, clients: Clients, errors_cfg: dict[str, Any]) -> CapResult:
    if res.provider == "keel-stack":
        ok = bool((eff.get("grafana") or {}).get("enabled", True))
        res.status, res.verified = ("ok", True) if ok else ("missing", False)
        res.summary = "自建 Grafana 部署注解（keel Contract B）" if ok else "Grafana 没启用"
        return res
    slug = str(errors_cfg.get("project") or svc["name"])
    client = clients.sentry(str(errors_cfg.get("organization") or ""))
    if client is None:
        return _no_creds(res, "SENTRY_AUTH_TOKEN / SENTRY_ORG", [SENTRY_TOKEN_HINT, SENTRY_ORG_HINT], clients.offline)
    res.verified = True
    proj = client.project(slug)
    if not proj:
        res.summary = f"Sentry 项目 {slug} 不存在"
        res.next_steps.append(f"先接好 errors（keel-stack apply --service {svc['name']}）")
        return res
    has = bool(client.releases(proj.get("id")))
    res.status = "ok" if has else "partial"
    res.summary = "Sentry 已有 release 记录" if has else "Sentry 项目还没有任何 release"
    if not has:
        res.next_steps.append("在 CI 发布步骤里加：sentry-cli releases new $VERSION && sentry-cli releases finalize $VERSION（或用 keel 的发布流程）")
    return res


def _achieved_level(svc: dict[str, Any], results: dict[str, CapResult], counts: tuple[str, ...] = ("ok", "n/a")) -> str | None:
    reached = None
    for lv in LEVELS:
        if all(results[c].status in counts for c in required_capabilities(svc, lv)):
            reached = lv
        else:
            break
    return reached


def diagnose(eff: dict[str, Any], base_dir: pathlib.Path, only: str | None = None, offline: bool = False) -> dict[str, Any]:
    services, errors = load_service_health(eff, base_dir)
    if errors:
        raise ValueError("; ".join(errors))
    clients = Clients(offline=offline)
    out_services = []
    totals = {k: 0 for k in STATUS_LABEL}
    for svc in services:
        if only and svc["name"] != only:
            continue
        required = set(required_capabilities(svc))
        results: dict[str, CapResult] = {}
        provs = svc["providers"]
        for capname in CAPABILITIES:
            cfg = provs[capname]
            res = CapResult(capname, cfg.get("provider"), cfg.get("source", ""), capname in required)
            try:
                if capname == "heartbeat" and not svc["heartbeats"]:
                    res = _check_heartbeat(svc, eff, res, clients)
                elif not res.provider:
                    res.summary = "没有声明用哪家服务"
                    res.next_steps.append(f"在 health.yml 的 providers.{capname} 声明服务商（可选：{', '.join(p for p in CAPABILITIES[capname] if p != 'none')}）")
                elif res.provider == "none":
                    res.summary = "已声明不使用（none）"
                elif capname == "uptime":
                    _check_uptime(svc, eff, res, clients)
                elif capname == "notify":
                    _check_notify(svc, eff, res, cfg)
                elif capname == "errors":
                    _check_errors(svc, eff, res, clients, cfg, provs["notify"])
                elif capname == "heartbeat":
                    _check_heartbeat(svc, eff, res, clients)
                elif capname == "deploy_markers":
                    _check_deploy_markers(svc, eff, res, clients, provs["errors"])
            except VendorError as exc:
                res.status, res.verified = "unverified", False
                res.summary = f"调用服务商 API 失败：{exc}"
            results[capname] = res
            totals[res.status] += 1
        out_services.append(
            {
                "name": svc["name"],
                "tier": svc["tier"],
                "target_level": svc["level"],
                "kind": svc["kind"],
                "origin": svc.get("origin") or {"kind": "inline"},
                "achieved_level": _achieved_level(svc, results),
                # Highest level reachable if every unverified capability turns out connected:
                # tells "blocked only by missing credentials" apart from "really not connected".
                "level_if_verified": _achieved_level(svc, results, ("ok", "n/a", "unverified")),
                "capabilities": [asdict(r) for r in results.values()],
            }
        )
    return {
        "version": 1,
        "stack": eff.get("name", ""),
        "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "offline": offline,
        "services": out_services,
        "summary": totals,
        "sources": source_report(eff, base_dir),
    }


def _width(text: str) -> int:
    """Terminal columns: CJK and emoji take two."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 0 if unicodedata.combining(ch) else 1 for ch in text)


def _pad(text: str, width: int) -> str:
    return text + " " * max(1, width - _width(text))


def render_text(report: dict[str, Any]) -> str:
    env_steps: dict[str, str] = {}
    lines = [f"keel-stack 体检报告（stack: {report['stack']}）" + ("  [离线：只看声明]" if report["offline"] else ""), ""]
    src = render_source_lines(report.get("sources") or {"entries": [], "issues": []})
    if src:
        lines.extend([*src, ""])
    if not report["services"]:
        lines.append("没有被管理的服务：在 stack.yml services[] 里给服务加 tier 或 health_file。")
    for s in report["services"]:
        reached = s["achieved_level"] or "未达到 L0"
        ceiling = s.get("level_if_verified")
        if ceiling and ceiling != s["achieved_level"]:
            reached += f"（有未核实项：补齐凭据后最高可能 {ceiling}）"
        lines.append(f"━━ {s['name']}  [{s['tier']} · {s['kind']}]  目标 {s['target_level']} · 当前 {reached}")
        lines.append(f"  来源：{origin_label(s.get('origin') or {})}")
        for c in s["capabilities"]:
            req = "" if c["required"] else "（目标等级不要求）"
            prov = c["provider"] or "未声明"
            lines.append(f"  {_pad(STATUS_LABEL[c['status']], 12)} {_pad(CAP_LABEL[c['capability']], 26)} {_pad(prov, 12)} {c['summary']}{req}")
            for chk in c["checks"]:
                mark = "✔" if chk["ok"] else ("✘" if chk["ok"] is False else "…")
                lines.append(f"       {mark} {chk['name']}" + (f"：{chk['detail']}" if chk["detail"] else ""))
            for step in c["next_steps"]:
                if step.startswith("export "):
                    env_steps.setdefault(step.split("=")[0], step)
                    lines.append(f"       → 需要 {step.split('=')[0][len('export '):]}（见文末）")
                else:
                    lines.append(f"       → {step}")
        lines.append("")
    if env_steps:
        lines.append("需要设置的环境变量（只放在环境里，不要写进文件）：")
        lines.extend(f"  {v}" for v in env_steps.values())
        lines.append("")
    t = report["summary"]
    lines.append(f"汇总：已接好 {t['ok']} · 部分接好 {t['partial']} · 没接 {t['missing']} · 未核实 {t['unverified']} · 不适用 {t['n/a']}")
    lines.append("能自动补齐的部分（建项目、告警规则、拨测和心跳）：keel-stack plan 看计划，keel-stack apply 执行。")
    return "\n".join(lines)


def exit_code(report: dict[str, Any], fail_on: str | None) -> int:
    """fail_on: missing | partial | unverified. Only capabilities required by the target level count."""
    if not fail_on:
        return 0
    bad = {"missing": {"missing"}, "partial": {"missing", "partial"}, "unverified": {"missing", "partial", "unverified"}}[fail_on]
    for s in report["services"]:
        for c in s["capabilities"]:
            if c["required"] and c["status"] in bad:
                return 1
    return 0


def to_json(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2)
