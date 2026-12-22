"""`keel-stack verify`: prove alerts really arrive, end to end.

Without --yes it only prints the plan. With --yes it sends real test signals:

- notify:  a test card through the shared notifier (keel_stack/notify.py); Feishu
           confirms receipt with code == 0.
- errors:  a test error to Sentry via the DSN. It then confirms that Sentry
           ingested it (API) and that alert-relay received the resulting alert
           and delivered it (relay /verify/sentry/<event_id>).
- uptime:  Better Stack monitors covering the probes are up; with --yes, a test
           incident is opened and resolved so its notifications fire.

Steps that cannot be confirmed automatically are marked "manual" with what to
look for. In a dry-run, a missing credential or setting is marked "blocked"
(what to set before --yes) and the rest of the plan is still printed; only with
--yes does it count as a failure. Credentials come from the environment only and
are never printed.
"""
from __future__ import annotations

import json
import os
import pathlib
import time
import urllib.parse
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from . import notify
from .health.model import load_service_health, sentry_tag
from .vendors import betterstack, feishu, sentry
from .vendors.http import VendorError, request_json

POLL_SECONDS = float(os.environ.get("KEEL_VERIFY_POLL_SECONDS", "2"))
STEP_LABEL = {"ok": "✅", "failed": "❌", "manual": "👀 需人工确认", "planned": "📝 计划", "skipped": "➖ 跳过", "blocked": "⛔ 执行前需要"}


@dataclass
class Step:
    name: str
    status: str  # ok | failed | manual | planned | skipped | blocked (dry-run only: a prerequisite is missing)
    detail: str = ""


@dataclass
class CapVerify:
    service: str
    capability: str
    provider: str | None
    steps: list[Step] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return any(s.status == "failed" for s in self.steps)

    @property
    def blocked(self) -> bool:
        return any(s.status == "blocked" for s in self.steps)


def _missing(res: CapVerify, yes: bool, name: str, detail: str) -> None:
    """A prerequisite is missing: a failure with --yes; in a dry-run, a note on what to set first."""
    res.steps.append(Step(name, "failed" if yes else "blocked", detail))


def _poll(fn: Any, timeout: float) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        out = fn()
        if out or time.monotonic() >= deadline:
            return out
        time.sleep(POLL_SECONDS)


def verify_notify(svc: dict[str, Any], eff: dict[str, Any], res: CapVerify, yes: bool, marker: str) -> None:
    cfg = svc["providers"]["notify"]
    route = str(cfg.get("route") or "p0_prod")
    env_var, url = feishu.route_webhook(eff, route)
    if res.provider != "feishu":
        res.steps.append(Step("通知渠道", "skipped", f"{res.provider or '未声明'}：第一版只端到端验证 feishu"))
        return
    title = f"[keel-stack verify] {svc['name']} 通知测试 {marker}"
    if not url:
        _missing(res, yes, "飞书 webhook", f"{env_var} 未设置")
        if yes:
            return
    if not yes:
        res.steps.append(Step("发送测试卡片", "planned", f"向路由 {route}（{env_var}）发送：{title}"))
        return
    out = notify.send_reliable(
        provider="feishu",
        primary_url=url,
        fallback_url="",
        sign_secret=os.environ.get("FEISHU_SIGN_SECRET", ""),
        title=title,
        message=f"这是 keel-stack 的通知链路测试（服务 {svc['name']}，路由 {route}）。收到即说明告警能送达，无需处理。",
        severity="P2",
        event="keel-stack.verify",
        color="blue",
        retries=2,
        retry_delay=1.0,
        user_agent="keel-stack-verify/1",
    )
    if out["delivered"]:
        res.steps.append(Step("发送测试卡片", "ok", "飞书接口确认收到（code=0）"))
        res.steps.append(Step("群里看到卡片", "manual", f"在飞书群确认看到标题含「{marker}」的卡片"))
    else:
        res.steps.append(Step("发送测试卡片", "failed", str(out["detail"])))


def _relay_seen(relay_url: str, event_id: str) -> dict[str, Any] | None:
    url = relay_url.rstrip("/") + f"/verify/sentry/{event_id}"
    token = os.environ.get("ALERT_RELAY_WEBHOOK_TOKEN", "").strip()
    if token:
        url += "?" + urllib.parse.urlencode({"token": token})
    try:
        status, data = request_json("GET", url)
    except VendorError:
        return None
    return data if status == 200 and isinstance(data, dict) and data.get("received") else None


def verify_errors(svc: dict[str, Any], res: CapVerify, yes: bool, marker: str, timeout: float) -> None:
    if res.provider != "sentry":
        res.steps.append(Step("错误上报", "skipped", f"{res.provider or '未声明'}：第一版只端到端验证 sentry"))
        return
    cfg = svc["providers"]["errors"]
    relay = str(svc["providers"]["notify"].get("relay_url") or "")
    slug = str(cfg.get("project") or svc["name"])
    base, token, org = sentry.credentials(str(cfg.get("organization") or ""))
    client = sentry.SentryClient(base, token, org) if token and org else None
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if not dsn and client:
        try:
            dsn = sentry.dsn_from_api(client, slug)
        except VendorError as exc:
            res.steps.append(Step("获取 DSN", "failed", str(exc)))
            return
    if not dsn:
        _missing(res, yes, "获取 DSN", "没有 SENTRY_DSN，也没有可用的 SENTRY_AUTH_TOKEN / SENTRY_ORG 去查")
        if yes:
            return
    message = f"keel-stack verify {svc['name']} {marker}"
    if not yes:
        res.steps.append(Step("发送测试错误", "planned", f"向 Sentry 项目 {slug} 发送一条错误：{message}"))
        sentry_check = "Sentry 收到" if client else "Sentry 收到（没有 SENTRY_AUTH_TOKEN / SENTRY_ORG，这一步要人工确认）"
        relay_check = "alert-relay 投递到飞书" if relay else "投递到飞书（没有 providers.notify.relay_url，这一步要人工确认）"
        res.steps.append(Step("确认送达", "planned", f"等待 {sentry_check} → 新 issue 告警规则触发 → {relay_check}"))
        return
    try:
        tag = sentry_tag(svc)
        event_id = sentry.send_test_event(dsn, message, svc["name"], {tag[0]: tag[1]} if tag else None)
    except VendorError as exc:
        res.steps.append(Step("发送测试错误", "failed", str(exc)))
        return
    res.steps.append(Step("发送测试错误", "ok", f"Sentry 已接收 event_id={event_id}"))
    if client:
        found = _poll(lambda: client.event(slug, event_id), timeout)
        res.steps.append(
            Step("Sentry 处理完成", "ok" if found else "failed", "在项目里查到这条事件" if found else f"{int(timeout)} 秒内没在项目 {slug} 里查到这条事件")
        )
    else:
        res.steps.append(Step("Sentry 处理完成", "manual", "没有 SENTRY_AUTH_TOKEN，无法查询；请在 Sentry 里确认出现这条 issue"))
    if relay:
        seen = _poll(lambda: _relay_seen(relay, event_id), timeout)
        if not seen:
            res.steps.append(Step("告警规则 → alert-relay", "failed", f"{int(timeout)} 秒内 alert-relay 没收到这条告警：检查新 issue 告警规则与 webhook（keel-stack doctor）"))
        elif seen.get("delivered"):
            res.steps.append(Step("告警规则 → alert-relay → 飞书", "ok", f"alert-relay 已收到并投递成功（路由 {seen.get('route')}）"))
            res.steps.append(Step("群里看到卡片", "manual", f"在飞书群确认看到标题含「{message}」的卡片"))
        else:
            res.steps.append(Step("alert-relay → 飞书", "failed", "alert-relay 收到了告警，但投递飞书失败：检查 relay 的 webhook 环境变量"))
    else:
        res.steps.append(Step("告警送达飞书", "manual", f"没有 providers.notify.relay_url，无法自动确认；请在飞书群确认看到「{message}」"))
    res.steps.append(Step("清理", "manual", "在 Sentry 里把这条测试 issue 标记为已解决（environment=keel-stack-verify）"))


def verify_uptime(svc: dict[str, Any], res: CapVerify, yes: bool, marker: str, hold: float) -> None:
    if res.provider != "betterstack":
        res.steps.append(Step("拨测", "skipped", f"{res.provider or '未声明'}：自建拨测请用 keel-stack notify-test 验证通知"))
        return
    if not svc["probes"]:
        res.steps.append(Step("拨测", "skipped", "没有声明探针地址（probes），没有可验证的监控"))
        return
    summary = f"keel-stack verify: {svc['name']} 测试事件 {marker}"
    base, token = betterstack.credentials()
    if not token:
        _missing(res, yes, "Better Stack", "缺少 BETTERSTACK_API_TOKEN")
        if yes:
            return
        for kind, url in sorted(svc["probes"].items()):
            res.steps.append(Step(f"监控 {kind}", "planned", f"确认 {url} 有 Better Stack 监控且状态为 up"))
        res.steps.append(Step("测试事件", "planned", f"在 Better Stack 开一个测试事件「{summary}」，{int(hold)} 秒后自动解决"))
        return
    client = betterstack.BetterStackClient(base, token)
    try:
        for kind, url in sorted(svc["probes"].items()):
            m = client.covering_monitor(url)
            state = str(((m or {}).get("attributes") or {}).get("status") or "")
            if not m:
                res.steps.append(Step(f"监控 {kind}", "failed", f"{url} 没有监控"))
            else:
                res.steps.append(Step(f"监控 {kind}", "ok" if state in ("up", "") else "failed", f"{url} 状态 {state or 'unknown'}"))
        if not yes:
            res.steps.append(Step("测试事件", "planned", f"在 Better Stack 开一个测试事件「{summary}」，{int(hold)} 秒后自动解决"))
            return
        inc = client.create_incident(summary, "keel-stack 拨测通知链路测试，会自动解决，无需处理。")
        res.steps.append(Step("测试事件", "ok", f"已创建 incident {inc.get('id')}"))
        time.sleep(max(0.0, hold))
        client.resolve_incident(str(inc.get("id")))
        res.steps.append(Step("解决测试事件", "ok", "已自动解决"))
        res.steps.append(Step("通知送达", "manual", f"在飞书（或 Better Stack 配置的渠道）确认收到「{summary}」"))
    except VendorError as exc:
        res.steps.append(Step("Better Stack API", "failed", str(exc)))


def run_verify(
    eff: dict[str, Any],
    base_dir: pathlib.Path,
    only: str | None = None,
    capability: str = "all",
    yes: bool = False,
    timeout: float = 90.0,
    hold: float = 60.0,
) -> dict[str, Any]:
    services, errors = load_service_health(eff, base_dir)
    if errors:
        raise ValueError("; ".join(errors))
    marker = uuid.uuid4().hex[:8]
    results: list[CapVerify] = []
    caps = ["notify", "errors", "uptime"] if capability == "all" else [capability]
    for svc in services:
        if only and svc["name"] != only:
            continue
        for capname in caps:
            res = CapVerify(svc["name"], capname, svc["providers"][capname].get("provider"))
            if capname == "notify":
                verify_notify(svc, eff, res, yes, marker)
            elif capname == "errors":
                verify_errors(svc, res, yes, marker, timeout)
            elif capname == "uptime":
                verify_uptime(svc, res, yes, marker, hold)
            results.append(res)
    return {
        "version": 1,
        "dry_run": not yes,
        "marker": marker,
        "results": [{**asdict(r), "failed": r.failed} for r in results],
        "failed": any(r.failed for r in results),
        "blocked": any(r.blocked for r in results),
    }


def render_text(report: dict[str, Any]) -> str:
    head = "keel-stack 端到端验证" + ("（dry-run：只打印计划，加 --yes 才真正发送）" if report["dry_run"] else f"（标记 {report['marker']}）")
    lines = [head, ""]
    for r in report["results"]:
        lines.append(f"━━ {r['service']} · {r['capability']} · {r['provider'] or '未声明'}")
        for s in r["steps"]:
            lines.append(f"  {STEP_LABEL[s['status']]} {s['name']}" + (f"：{s['detail']}" if s["detail"] else ""))
        lines.append("")
    if report["failed"]:
        verdict = "有失败的步骤"
    elif report["dry_run"]:
        verdict = "计划如上" + ("；先补齐 ⛔ 标记的前提，再加 --yes 执行" if report.get("blocked") else "")
    else:
        verdict = "自动步骤全部通过，请完成 👀 标记的人工确认"
    lines.append("结果：" + verdict)
    return "\n".join(lines)


def to_json(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2)
