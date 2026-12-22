"""Sentry plugin: project, WebHooks plugin -> alert-relay, new-issue alert rules.

Desired state, per Sentry project used by `errors: sentry` services:
- the project exists (created in `providers.errors.team` / SENTRY_TEAM if not);
- the WebHooks plugin is enabled and points at <relay_url>/webhook/sentry
  (with ?token= when ALERT_RELAY_WEBHOOK_TOKEN is set); other URLs are kept;
- one new-issue rule calls the webhook. Services told apart by a tag
  (`tag_key`) each get their own rule, filtered on their tag.

Managed-by marker: rule names start with "keel-stack: ". Only those rules are
updated or (with --prune) deleted. Projects are never deleted. Read-only checks
(DSN, events received, releases) become "manual" items: things the app or the
release process has to do.
"""
from __future__ import annotations

import urllib.parse
from typing import Any

from ..vendors import sentry as api
from .base import MANAGED_PREFIX, Blocked, Change, Provider


def _svc_tag(svc: dict[str, Any]) -> tuple[str, str] | None:
    cfg = svc["providers"]["errors"]
    return (str(cfg["tag_key"]), str(cfg.get("tag_value") or svc["name"])) if cfg.get("tag_key") else None


def _webhook_path_matches(url: str) -> bool:
    return urllib.parse.urlsplit(url).path.rstrip("/").endswith("/webhook/sentry")


class SentryProvider(Provider):
    name = "sentry"
    title = "Sentry（错误上报、发版标记）"

    def services(self) -> list[dict[str, Any]]:
        return [s for s in self.ctx.services if s["providers"]["errors"].get("provider") == "sentry"]

    def _projects(self) -> dict[tuple[str, str], dict[str, Any]]:
        """(org, slug) -> services using it plus their settings."""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for svc in self.services():
            cfg = svc["providers"]["errors"]
            org = str(cfg.get("organization") or self.ctx.creds.get("sentry", "org"))
            slug = str(cfg.get("project") or svc["name"])
            p = out.setdefault((org, slug), {"services": [], "team": "", "relays": set(), "markers": False})
            p["services"].append(svc)
            p["team"] = p["team"] or str(cfg.get("team") or "")
            relay = str(svc["providers"]["notify"].get("relay_url") or "")
            if relay:
                p["relays"].add(relay)
            p["markers"] = p["markers"] or svc["providers"]["deploy_markers"].get("provider") == "sentry"
        return out

    def _client(self, org: str) -> api.SentryClient:
        base, token, org = api.credentials(org)
        return api.SentryClient(base, token, org)

    def read(self) -> dict[tuple[str, str], dict[str, Any]]:
        projects = self._projects()
        missing = []
        if not self.ctx.creds.get("sentry", "token"):
            missing.append(self.ctx.creds.var("sentry", "token"))
        if any(not org for org, _ in projects):
            missing.append(f"{self.ctx.creds.var('sentry', 'org')}（或 providers.errors.organization）")
        if missing:
            raise Blocked(missing)
        state: dict[tuple[str, str], dict[str, Any]] = {}
        for (org, slug), want in projects.items():
            client = self._client(org)
            proj = client.project(slug)
            cur: dict[str, Any] = {"client": client, "project": proj, "plugin": None, "rules": [], "keys": [], "tags": {}, "releases": None}
            if proj:
                cur["plugin"] = client.webhooks_plugin(slug)
                cur["rules"] = client.rules(slug)
                cur["keys"] = client.keys(slug)
                for svc in want["services"]:
                    cfg = svc["providers"]["errors"]
                    if cfg.get("tag_key"):
                        key = str(cfg["tag_key"])
                        if key not in cur["tags"]:
                            cur["tags"][key] = client.tag_values(slug, key)
                if want["markers"]:
                    cur["releases"] = client.releases(proj.get("id"))
            state[(org, slug)] = cur
        return state

    def preview(self) -> list[Change]:
        out = []
        for (org, slug), want in self._projects().items():
            names = [s["name"] for s in want["services"]]
            where = f"{org}/{slug}" if org else slug
            out.append(self.change("unknown", f"Sentry 项目 {where}", "有凭据后才能确认；不存在时新建", names))
            out.append(self.change("unknown", "WebHooks 插件 → alert-relay", "有凭据后才能确认是否已指向 alert-relay", names))
            for tag in self._wanted_rules(want):
                tagged = [s["name"] for s in want["services"] if _svc_tag(s) == tag]
                out.append(self.change("unknown", f"告警规则「{api.rule_name(tag)}」", "有凭据后才能确认是否已存在", tagged))
        return out

    @staticmethod
    def _wanted_rules(want: dict[str, Any]) -> list[tuple[str, str] | None]:
        tags: list[tuple[str, str] | None] = []
        for svc in want["services"]:
            tag = _svc_tag(svc)
            if tag not in tags:
                tags.append(tag)
        return tags

    def diff(self, state: dict[tuple[str, str], dict[str, Any]]) -> list[Change]:
        out: list[Change] = []
        for (org, slug), want in self._projects().items():
            cur = state[(org, slug)]
            client: api.SentryClient = cur["client"]
            names = [s["name"] for s in want["services"]]
            proj = cur["project"]

            # 1. Project
            if proj:
                out.append(self.change("ok", f"Sentry 项目 {org}/{slug}", "", names))
            else:
                team = want["team"] or self.ctx.creds.get("sentry", "team")
                if not team:
                    out.append(self.change(
                        "blocked", f"Sentry 项目 {org}/{slug}",
                        f"项目不存在；设置 {self.ctx.creds.var('sentry', 'team')}（或 providers.errors.team）后才能新建", names,
                    ))
                    continue
                out.append(self.change(
                    "create", f"Sentry 项目 {org}/{slug}", f"在 team {team} 里新建", names,
                    run=lambda c=client, t=team, s=slug: c.create_project(t, s, s),
                ))

            # 2. WebHooks plugin -> alert-relay
            relays = sorted(want["relays"])
            if not relays:
                out.append(self.change("blocked", "WebHooks 插件 → alert-relay", "在 stack.yml 的 providers.notify.relay_url 写上 alert-relay 的公网地址（Sentry 要能访问到）", names))
            elif len(relays) > 1:
                out.append(self.change("error", "WebHooks 插件 → alert-relay", f"共用项目 {slug} 的服务声明了不同的 relay_url：{', '.join(relays)}", names))
            else:
                out.extend(self._diff_plugin(client, slug, cur["plugin"], relays[0], names))

            # 3. New-issue rules (one per tag, or one for the project)
            out.extend(self._diff_rules(client, slug, cur["rules"], want, names))

            # 4. What the app / release process still has to do (not drift)
            out.extend(self._manual(org, slug, cur, want))
        return out

    def _diff_plugin(self, client: api.SentryClient, slug: str, plugin: dict[str, Any] | None, relay: str, names: list[str]) -> list[Change]:
        hook = api.relay_webhook_url(relay)
        target = hook
        token = self.ctx.creds.get("relay", "token")
        if token:
            target += "?" + urllib.parse.urlencode({"token": token})
        masked = api.mask_url(target)
        urls = api.plugin_urls(plugin)
        ours = [u for u in urls if u.startswith(hook)]
        stale = [u for u in urls if u not in ours and _webhook_path_matches(u)]  # an older relay_url
        keep = [u for u in urls if u not in ours and (u not in stale or not self.ctx.prune)]
        out = []
        if plugin and plugin.get("enabled") and ours == [target] and (not stale or not self.ctx.prune):
            out.append(self.change("ok", "WebHooks 插件 → alert-relay", masked, names))
        else:
            detail = f"启用并指向 {masked}" + (f"（保留已有的 {len(keep)} 个 webhook）" if keep else "")
            if stale and self.ctx.prune:
                detail += f"；去掉 {len(stale)} 个旧的 alert-relay 地址"
            new_urls = "\n".join(keep + [target])
            out.append(self.change("update", "WebHooks 插件 → alert-relay", detail, names, run=lambda: client.enable_webhooks(slug, new_urls)))
        if stale and not self.ctx.prune:
            out.append(self.change("orphan", "WebHooks 插件里旧的 alert-relay 地址", ", ".join(api.mask_url(u) for u in stale) + "（加 --prune 才会去掉）", names))
        return out

    def _diff_rules(self, client: api.SentryClient, slug: str, rules: list[dict[str, Any]], want: dict[str, Any], names: list[str]) -> list[Change]:
        out = []
        wanted = self._wanted_rules(want)
        wanted_names = {api.rule_name(t) for t in wanted}
        for tag in wanted:
            name = api.rule_name(tag)
            svc_names = [s["name"] for s in want["services"] if _svc_tag(s) == tag]
            when = f"出现带 {tag[0]}={tag[1]} 的新 issue 时调用 webhook" if tag else "出现新 issue 时调用 webhook"
            if api.has_webhook_rule(rules, tag):
                out.append(self.change("ok", f"告警规则「{name}」", when, svc_names))
                continue
            mine = next((r for r in rules if r.get("name") == name and r.get("id")), None)
            if mine:
                out.append(self.change("update", f"告警规则「{name}」", f"规则内容和声明不一致，改为：{when}", svc_names,
                                       run=lambda r=mine, t=tag: client.update_rule(slug, str(r["id"]), t)))
            else:
                out.append(self.change("create", f"告警规则「{name}」", when, svc_names, run=lambda t=tag: client.create_rule(slug, t)))
        for r in rules:
            name = str(r.get("name") or "")
            if name.startswith(MANAGED_PREFIX) and name not in wanted_names and r.get("id"):
                if self.ctx.prune:
                    out.append(self.change("delete", f"告警规则「{name}」", "keel-stack 建的，已不再声明", names,
                                           run=lambda r=r: client.delete_rule(slug, str(r["id"]))))
                else:
                    out.append(self.change("orphan", f"告警规则「{name}」", "keel-stack 建的，已不再声明（加 --prune 才会删除）", names))
        return out

    def _manual(self, org: str, slug: str, cur: dict[str, Any], want: dict[str, Any]) -> list[Change]:
        out = []
        proj = cur["project"]
        dsn_var = self.ctx.creds.var("sentry", "dsn")
        if not proj:
            names = [s["name"] for s in want["services"]]
            out.append(self.change("manual", "应用接入 Sentry SDK", f"项目建好后，在应用里设置 {dsn_var}（Sentry 项目 → Settings → Client Keys）", names))
            return out
        if not any(k.get("isActive", True) for k in cur["keys"]):
            out.append(self.change("manual", "Client Key（DSN）", f"项目 {slug} 没有启用的 Client Key：在 Sentry 项目 → Client Keys 里启用一个", [s["name"] for s in want["services"]]))
        for svc in want["services"]:
            cfg = svc["providers"]["errors"]
            if cfg.get("tag_key"):
                key, value = str(cfg["tag_key"]), str(cfg.get("tag_value") or svc["name"])
                if value not in cur["tags"].get(key, []):
                    out.append(self.change("manual", f"{svc['name']} 上报错误", f"项目 {slug} 里还没有带 {key}={value} 的事件：在应用里设置 {dsn_var}，并让事件带上 {key}={value}", [svc["name"]]))
            elif not proj.get("firstEvent"):
                out.append(self.change("manual", f"{svc['name']} 上报错误", f"项目 {slug} 还没收到过事件：在应用里设置 {dsn_var}", [svc["name"]]))
        if want["markers"] and not cur["releases"]:
            names = [s["name"] for s in want["services"] if s["providers"]["deploy_markers"].get("provider") == "sentry"]
            out.append(self.change("manual", "发版标记（Sentry release）", f"项目 {slug} 还没有 release：在发布流程里运行 sentry-cli releases new/finalize（或 getsentry/action-release）", names))
        return out
