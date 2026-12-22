"""`keel-stack setup sentry-feishu`: wire Sentry error alerts to Feishu.

For every managed service whose errors provider is sentry:

1. find the Sentry project (or create it in the declared team);
2. enable the WebHooks plugin and point it at <relay_url>/webhook/sentry
   (existing webhook URLs are kept);
3. create a "new issue" alert rule that fires the webhook.

alert-relay then turns those alerts into Feishu cards. Dry-run by default: it
prints the plan, and only --apply changes anything. Idempotent: re-running
after --apply makes no changes. Missing prerequisites (credentials, relay_url)
are all reported at once; a dry-run still prints the rest of the plan. Services
that share one Sentry project are wired once. Credentials come from the
environment only; the relay token is never printed.
"""
from __future__ import annotations

import json
import os
import pathlib
import urllib.parse
from dataclasses import asdict, dataclass, field
from typing import Any

from .health.model import load_service_health, sentry_tag
from .vendors import sentry
from .vendors.http import VendorError

ACTION_LABEL = {"exists": "✅ 已就绪", "planned": "📝 将会", "done": "🛠 已完成", "failed": "❌ 失败", "blocked": "⛔ 无法进行", "shared": "↪ 同上"}


@dataclass
class Action:
    name: str
    status: str  # exists | planned | done | failed | blocked | shared (same project as an earlier service)
    detail: str = ""


@dataclass
class ServiceSetup:
    service: str
    project: str
    actions: list[Action] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return any(a.status in ("failed", "blocked") for a in self.actions)


def _relay_target(relay_url: str) -> tuple[str, str]:
    """(url to configure in Sentry, masked url safe to print)."""
    url = sentry.relay_webhook_url(relay_url)
    token = os.environ.get("ALERT_RELAY_WEBHOOK_TOKEN", "").strip()
    if token:
        url += "?" + urllib.parse.urlencode({"token": token})
    return url, sentry.mask_url(url)


def setup_service(svc: dict[str, Any], apply: bool, shared_with: str | None = None) -> ServiceSetup:
    errors_cfg = svc["providers"]["errors"]
    notify_cfg = svc["providers"]["notify"]
    slug = str(errors_cfg.get("project") or svc["name"])
    res = ServiceSetup(svc["name"], slug)
    relay = str(notify_cfg.get("relay_url") or "")
    base, token, org = sentry.credentials(str(errors_cfg.get("organization") or ""))

    blockers = []
    if not token or not org:
        missing = " 和 ".join(v for v, have in (("SENTRY_AUTH_TOKEN", token), ("SENTRY_ORG", org)) if not have)
        blockers.append(Action("Sentry 凭据", "blocked", f"需要环境变量 {missing}" + ("（或 providers.errors.organization）" if not org else "")))
    if not relay:
        blockers.append(Action("alert-relay 地址", "blocked", "在 stack.yml 的 providers.notify.relay_url 写上 alert-relay 的公网地址（Sentry 要能访问到）"))
    if blockers:
        res.actions.extend(blockers)
        if not apply:
            # Still show what would happen, so the plan can be reviewed before credentials exist.
            where = f"{org}/{slug}" if org else slug
            hook = sentry.relay_webhook_url(relay) if relay else "<relay_url>/webhook/sentry"
            res.actions.append(Action("Sentry 项目", "planned", f"使用 {where}；不存在时在 providers.errors.team（或 SENTRY_TEAM）里创建（补齐上面的前提后才能确认）"))
            res.actions.append(Action("Webhook → alert-relay", "planned", f"启用 WebHooks 插件并指向 {hook}（保留已有的 webhook）"))
            tag = sentry_tag(svc)
            res.actions.append(Action("新 issue 告警规则", "planned", f"创建「{sentry.rule_name(tag)}」：出现新 issue 时调用 webhook"))
        return res
    if notify_cfg.get("provider") != "feishu":
        res.actions.append(Action("通知渠道", "exists", f"notify 是 {notify_cfg.get('provider') or '未声明'}：relay 会按它的配置转发，不一定是飞书"))
    client = sentry.SentryClient(base, token, org)
    target, masked = _relay_target(relay)
    tag = sentry_tag(svc)

    try:
        proj = client.project(slug)
        if shared_with:
            # Project and webhook were handled for the first service; a tagged service still needs its own rule.
            res.actions.append(Action("共用 Sentry 项目", "shared", f"和 {shared_with} 共用项目 {slug}，项目和 webhook 见上面的 {shared_with}"))
            if not proj and apply:
                proj = client.project(slug)
        elif proj:
            res.actions.append(Action("Sentry 项目", "exists", f"{org}/{slug}"))
        else:
            team = str(errors_cfg.get("team") or os.environ.get("SENTRY_TEAM", "")).strip()
            if not team:
                res.actions.append(Action("创建 Sentry 项目", "blocked", f"项目 {org}/{slug} 不存在；设置 SENTRY_TEAM（或 providers.errors.team）后才能创建"))
                return res
            if apply:
                client.create_project(team, svc["name"], slug)
                res.actions.append(Action("创建 Sentry 项目", "done", f"{org}/{slug}（team {team}）"))
            else:
                res.actions.append(Action("创建 Sentry 项目", "planned", f"{org}/{slug}（team {team}）"))

        plugin = client.webhooks_plugin(slug) if proj and not shared_with else None
        urls = sentry.plugin_urls(plugin)
        ours = [u for u in urls if u.startswith(sentry.relay_webhook_url(relay))]
        if shared_with:
            pass
        elif plugin and plugin.get("enabled") and ours == [target]:
            res.actions.append(Action("Webhook → alert-relay", "exists", masked))
        else:
            keep = [u for u in urls if u not in ours]
            new_urls = "\n".join(keep + [target])
            note = f"{masked}" + (f"（保留已有的 {len(keep)} 个 webhook）" if keep else "")
            if apply:
                client.enable_webhooks(slug, new_urls)
                res.actions.append(Action("Webhook → alert-relay", "done", note))
            else:
                res.actions.append(Action("Webhook → alert-relay", "planned", "启用 WebHooks 插件并指向 " + note))

        rules = client.rules(slug) if proj else []
        rule = sentry.rule_name(tag)
        when = f"出现带 {tag[0]}={tag[1]} 的新 issue 时调用 webhook" if tag else "出现新 issue 时调用 webhook"
        if sentry.has_webhook_rule(rules, tag):
            res.actions.append(Action("新 issue 告警规则", "exists", "已有发往 webhook 的规则" + (f"（{tag[0]}={tag[1]}）" if tag else "")))
        elif apply:
            client.create_rule(slug, tag)
            res.actions.append(Action("新 issue 告警规则", "done", f"已创建「{rule}」"))
        else:
            res.actions.append(Action("新 issue 告警规则", "planned", f"创建「{rule}」：{when}"))
    except VendorError as exc:
        res.actions.append(Action("Sentry API", "failed", str(exc)))
        return res

    if not any(a.status == "planned" for a in res.actions):
        res.actions.append(Action("应用侧", "exists", "在应用里设置 SENTRY_DSN（Sentry 项目 → Settings → Client Keys），然后运行 keel-stack verify --capability errors --yes"))
    return res


def run_setup(eff: dict[str, Any], base_dir: pathlib.Path, only: str | None = None, apply: bool = False) -> dict[str, Any]:
    services, errors = load_service_health(eff, base_dir)
    if errors:
        raise ValueError("; ".join(errors))
    results: list[ServiceSetup] = []
    wired: dict[tuple[str, str, str], str] = {}  # (org, project, relay) -> first service wired there
    for svc in services:
        if (only and svc["name"] != only) or svc["providers"]["errors"].get("provider") != "sentry":
            continue
        errors_cfg = svc["providers"]["errors"]
        slug = str(errors_cfg.get("project") or svc["name"])
        _, _, org = sentry.credentials(str(errors_cfg.get("organization") or ""))
        key = (org, slug, str(svc["providers"]["notify"].get("relay_url") or ""))
        if key in wired:
            if sentry_tag(svc):
                results.append(setup_service(svc, apply, shared_with=wired[key]))
                continue
            shared = ServiceSetup(svc["name"], slug)
            shared.actions.append(Action("共用 Sentry 项目", "shared", f"和 {wired[key]} 共用项目 {slug}，接入步骤见上面的 {wired[key]}"))
            results.append(shared)
            continue
        wired[key] = svc["name"]
        results.append(setup_service(svc, apply))
    return {
        "version": 1,
        "recipe": "sentry-feishu",
        "apply": apply,
        "results": [{**asdict(r), "failed": r.failed} for r in results],
        "failed": any(r.failed for r in results),
    }


def render_text(report: dict[str, Any]) -> str:
    lines = ["keel-stack setup sentry-feishu" + ("" if report["apply"] else "（dry-run：只打印计划，加 --apply 才会改动 Sentry）"), ""]
    if not report["results"]:
        lines.append("没有 errors 声明为 sentry 的服务。")
    for r in report["results"]:
        lines.append(f"━━ {r['service']}（Sentry 项目 {r['project']}）")
        for a in r["actions"]:
            lines.append(f"  {ACTION_LABEL[a['status']]} {a['name']}" + (f"：{a['detail']}" if a["detail"] else ""))
        lines.append("")
    if not report["apply"] and any(a["status"] == "planned" for r in report["results"] for a in r["actions"]):
        lines.append("确认无误后运行同一命令并加 --apply。")
    return "\n".join(lines)


def to_json(report: dict[str, Any]) -> str:
    return json.dumps(report, ensure_ascii=False, indent=2)
