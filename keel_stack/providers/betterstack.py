"""Better Stack plugin: uptime monitors for probes, heartbeats for background work.

Desired state:
- every probe URL of a service with `uptime: betterstack` is covered by an
  unpaused monitor (any monitor on that URL counts, including hand-made ones);
- every heartbeat of a service with `heartbeat: betterstack` exists and is not
  paused (a heartbeat named exactly as declared counts, made by hand or not).

What keel-stack creates is named "keel-stack: ..." (the managed-by marker):
monitors "keel-stack: <service> <probe>", heartbeats "keel-stack: <name>".
Only those are updated (check frequency, period, paused) or, with --prune,
deleted when no longer declared.

Monitor check frequency comes from the tier (critical / standard 180s, the
shortest on Better Stack's free plan; best-effort 300s) and can be set with
`providers.uptime.check_frequency`. Heartbeat period + grace = max_age, with
grace a fifth of it.

Not automated (reported as manual): wiring Better Stack's escalation policy to
Feishu, and putting each heartbeat's ping URL into the app (the URL is a secret;
it is never printed).
"""
from __future__ import annotations

from typing import Any

from ..vendors import betterstack as api
from .base import Blocked, Change, Provider

TIER_CHECK_FREQUENCY = {"critical": 180, "standard": 180, "best-effort": 300}


def heartbeat_timing(max_age_seconds: int) -> tuple[int, int]:
    """(period, grace) so that an alert fires once max_age passes without a ping."""
    grace = max(0, max_age_seconds // 5)
    period = max(30, max_age_seconds - grace)
    return period, grace


class BetterStackProvider(Provider):
    name = "betterstack"
    title = "Better Stack（拨测、心跳）"

    def _uptime_services(self) -> list[dict[str, Any]]:
        return [s for s in self.ctx.services if s["providers"]["uptime"].get("provider") == "betterstack" and s["probes"]]

    def _heartbeat_services(self) -> list[dict[str, Any]]:
        return [s for s in self.ctx.services if s["providers"]["heartbeat"].get("provider") == "betterstack" and s["heartbeats"]]

    def services(self) -> list[dict[str, Any]]:
        seen = {s["name"]: s for s in self._uptime_services() + self._heartbeat_services()}
        return list(seen.values())

    def _wanted_monitors(self) -> dict[str, dict[str, Any]]:
        """normalized URL -> what the monitor should look like."""
        out: dict[str, dict[str, Any]] = {}
        for svc in self._uptime_services():
            freq = int(svc["providers"]["uptime"].get("check_frequency") or TIER_CHECK_FREQUENCY[svc["tier"]])
            for kind, url in sorted(svc["probes"].items()):
                key = api.normalize_url(url)
                if key in out:
                    out[key]["services"].append(svc["name"])
                    out[key]["check_frequency"] = min(out[key]["check_frequency"], freq)
                    continue
                out[key] = {"url": url, "name": f"{api.MANAGED_PREFIX}{svc['name']} {kind}", "check_frequency": freq, "services": [svc["name"]]}
        return out

    def _wanted_heartbeats(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for svc in self._heartbeat_services():
            for hb in svc["heartbeats"]:
                period, grace = heartbeat_timing(int(hb["max_age_seconds"]))
                if hb["name"] in out:
                    out[hb["name"]]["services"].append(svc["name"])
                    continue
                out[hb["name"]] = {"name": hb["name"], "max_age": hb["max_age"], "period": period, "grace": grace, "services": [svc["name"]]}
        return out

    def read(self) -> api.BetterStackClient:
        base, token = api.credentials()
        if not token:
            raise Blocked([self.ctx.creds.var("betterstack", "token")])
        client = api.BetterStackClient(base, token)
        client.monitors()
        client.heartbeats()
        return client

    def preview(self) -> list[Change]:
        out = [self.change("unknown", f"拨测 {m['url']}", "有凭据后才能确认是否已有监控；没有就新建", m["services"]) for m in self._wanted_monitors().values()]
        out += [self.change("unknown", f"心跳 {h['name']}", "有凭据后才能确认是否已存在；没有就新建", h["services"]) for h in self._wanted_heartbeats().values()]
        return out

    def diff(self, client: api.BetterStackClient) -> list[Change]:
        out = self._diff_monitors(client) + self._diff_heartbeats(client)
        if self._uptime_services() or self._heartbeat_services():
            out.append(self.change(
                "manual", "Better Stack 告警发到飞书",
                "在 Better Stack 的 escalation policy 里接上飞书（webhook 或集成）；接口不提供这项配置，用 keel-stack verify --capability uptime --yes 验证",
                [s["name"] for s in self.services()],
            ))
        return out

    def _diff_monitors(self, client: api.BetterStackClient) -> list[Change]:
        out: list[Change] = []
        wanted = self._wanted_monitors()
        for key, w in wanted.items():
            m = client.covering_monitor(w["url"])
            res = f"拨测 {w['url']}"
            if not m:
                attrs = {"monitor_type": "status", "url": w["url"], "pronounceable_name": w["name"], "check_frequency": w["check_frequency"]}
                out.append(self.change("create", res, f"新建监控「{w['name']}」，每 {w['check_frequency']} 秒检查一次", w["services"],
                                       run=lambda a=attrs: client.create_monitor(a)))
                continue
            attrs = m.get("attributes") or {}
            managed = str(attrs.get("pronounceable_name") or "").startswith(api.MANAGED_PREFIX)
            if not managed:
                if attrs.get("paused"):
                    out.append(self.change("manual", res, "已有手动建的监控，但已暂停：在 Better Stack 里恢复（keel-stack 不改手动建的监控）", w["services"]))
                else:
                    out.append(self.change("ok", res, "已有监控（手动建的，keel-stack 不改动）", w["services"]))
                continue
            patch: dict[str, Any] = {}
            if attrs.get("paused"):
                patch["paused"] = False
            if attrs.get("check_frequency") is not None and int(attrs["check_frequency"]) != w["check_frequency"]:
                patch["check_frequency"] = w["check_frequency"]
            if patch:
                what = "、".join(({"paused": "恢复（取消暂停）", "check_frequency": f"检查间隔改为 {w['check_frequency']} 秒"})[k] for k in patch)
                out.append(self.change("update", res, what, w["services"], run=lambda i=str(m["id"]), p=patch: client.update_monitor(i, p)))
            else:
                out.append(self.change("ok", res, f"监控「{attrs.get('pronounceable_name')}」", w["services"]))
            if str(attrs.get("status") or "") == "down":
                out.append(self.change("manual", res, "监控当前是 down：服务可能真的挂了，先确认", w["services"]))
        for m in client.monitors():
            attrs = m.get("attributes") or {}
            name = str(attrs.get("pronounceable_name") or "")
            if name.startswith(api.MANAGED_PREFIX) and api.normalize_url(str(attrs.get("url") or "")) not in wanted:
                out.append(self._orphan(f"拨测监控「{name}」", lambda i=str(m["id"]): client.delete_monitor(i)))
        return out

    def _diff_heartbeats(self, client: api.BetterStackClient) -> list[Change]:
        out: list[Change] = []
        wanted = self._wanted_heartbeats()
        for name, w in wanted.items():
            h = client.heartbeat_named(name)
            res = f"心跳 {name}"
            managed_name = api.MANAGED_PREFIX + name
            if not h:
                attrs = {"name": managed_name, "period": w["period"], "grace": w["grace"]}
                out.append(self.change("create", res, f"新建心跳「{managed_name}」（超过 {w['max_age']} 没收到就告警）", w["services"],
                                       run=lambda a=attrs: client.create_heartbeat(a)))
                out.append(self._ping_url_step(managed_name, w, new=True))
                continue
            attrs = h.get("attributes") or {}
            hname = str(attrs.get("name") or "")
            if hname != managed_name:
                if attrs.get("paused"):
                    out.append(self.change("manual", res, "已有手动建的心跳，但已暂停：在 Better Stack 里恢复（keel-stack 不改手动建的心跳）", w["services"]))
                else:
                    out.append(self.change("ok", res, "已有心跳（手动建的，keel-stack 不改动）", w["services"]))
            else:
                patch: dict[str, Any] = {}
                if attrs.get("paused"):
                    patch["paused"] = False
                if attrs.get("period") is not None and (int(attrs["period"]), int(attrs.get("grace") or 0)) != (w["period"], w["grace"]):
                    patch["period"], patch["grace"] = w["period"], w["grace"]
                if patch:
                    what = "恢复（取消暂停）" if "paused" in patch else ""
                    if "period" in patch:
                        what += ("、" if what else "") + f"周期改为 {w['period']} 秒 + 宽限 {w['grace']} 秒（= max_age {w['max_age']}）"
                    out.append(self.change("update", res, what, w["services"], run=lambda i=str(h["id"]), p=patch: client.update_heartbeat(i, p)))
                else:
                    out.append(self.change("ok", res, f"心跳「{hname}」", w["services"]))
            if str(attrs.get("status") or "") == "pending":
                out.append(self._ping_url_step(hname, w, new=False))
        for h in client.heartbeats():
            hname = str((h.get("attributes") or {}).get("name") or "")
            if hname.startswith(api.MANAGED_PREFIX) and hname[len(api.MANAGED_PREFIX):] not in wanted:
                out.append(self._orphan(f"心跳「{hname}」", lambda i=str(h["id"]): client.delete_heartbeat(i)))
        return out

    def _ping_url_step(self, hb_name: str, w: dict[str, Any], new: bool) -> Change:
        why = "建好后" if new else "还没收到过心跳："
        return self.change(
            "manual", f"心跳 {w['name']} 的上报",
            f"{why}在 Better Stack → Heartbeats →「{hb_name}」复制 URL，放进应用的环境变量（不要提交到仓库），任务每次成功后请求一次",
            w["services"],
        )

    def _orphan(self, resource: str, run: Any) -> Change:
        if self.ctx.prune:
            return self.change("delete", resource, "keel-stack 建的，已不再声明", [], run=run)
        return self.change("orphan", resource, "keel-stack 建的，已不再声明（加 --prune 才会删除）", [])
