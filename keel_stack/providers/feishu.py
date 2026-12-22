"""Feishu plugin: every alert route used by a service has a bot webhook.

A Feishu custom bot can only be created in the Feishu client, so there is
nothing for `apply` to create here. The plugin reads which webhook each route
resolves to (environment / .env) and reports what is missing as manual items.
Delivery itself is proven by `keel-stack verify --capability notify --yes`.
"""
from __future__ import annotations

from typing import Any

from ..vendors import feishu as api
from .base import Change, Provider


class FeishuProvider(Provider):
    name = "feishu"
    title = "飞书（告警通知）"

    def services(self) -> list[dict[str, Any]]:
        return [s for s in self.ctx.services if s["providers"]["notify"].get("provider") == "feishu"]

    def _routes(self) -> dict[str, list[str]]:
        routes: dict[str, list[str]] = {}
        for svc in self.services():
            routes.setdefault(str(svc["providers"]["notify"].get("route") or "p0_prod"), []).append(svc["name"])
        return routes

    def read(self) -> dict[str, tuple[str, str]]:
        return {route: api.route_webhook(self.ctx.eff, route) for route in self._routes()}

    def diff(self, state: dict[str, tuple[str, str]]) -> list[Change]:
        out = []
        for route, names in sorted(self._routes().items()):
            env_var, url = state[route]
            resource = f"路由 {route} 的飞书机器人"
            if not url:
                out.append(self.change("manual", resource, f"在飞书群里加自定义机器人，把 webhook 地址放进环境变量 {env_var}（或 ALERT_WEBHOOK_URL）；建议开启签名校验（{self.ctx.creds.var('feishu', 'sign_secret')}）", names))
            elif not api.is_feishu_webhook(url):
                out.append(self.change("manual", resource, f"{env_var} 已设置，但不像飞书机器人 webhook（https://open.feishu.cn/open-apis/bot/v2/hook/...）", names))
            else:
                out.append(self.change("ok", resource, f"{env_var} 已设置（真实送达用 keel-stack verify --capability notify --yes 验证）", names))
        return out
