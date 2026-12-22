"""`keel-stack plan` / `keel-stack apply`: make the providers match the YAML.

Like Terraform, without a state file: every run reads each provider's current
state through its API, compares it with stack.yml + health.yml, and lists what
is missing, what would be created and what would be changed. `apply` carries
out exactly that plan (after confirmation, or with --yes) and is idempotent.
Only resources keel-stack created (managed-by marker) are changed or deleted;
deleting needs --prune.
"""
from __future__ import annotations

import json
import pathlib
import sys
from dataclasses import dataclass, field
from typing import Any

from .doctor import _pad
from .health.model import load_service_health, origin_label, render_source_lines, source_report
from .providers import ACTION_LABEL, ACTIONS, REGISTRY, WRITE_ACTIONS, Blocked, Change, Context, Provider
from .vendors.http import VendorError


@dataclass
class ProviderPlan:
    provider: Provider
    changes: list[Change] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)


@dataclass
class Plan:
    providers: list[ProviderPlan]
    levels: list[dict[str, Any]] = field(default_factory=list)
    # stack.yml health_sources: files found per entry, and files that were not found / not readable.
    sources: dict[str, Any] = field(default_factory=lambda: {"entries": [], "issues": []})

    def changes(self) -> list[Change]:
        return [c for pp in self.providers for c in pp.changes]

    def writes(self) -> list[Change]:
        return [c for c in self.changes() if c.action in WRITE_ACTIONS]

    def summary(self) -> dict[str, int]:
        out = {a: 0 for a in ACTIONS}
        for c in self.changes():
            out[c.action] += 1
        return out

    @property
    def drift(self) -> bool:
        """Something to do, a provider whose state could not be read, or a health.yml source problem."""
        s = self.summary()
        return bool(s["create"] or s["update"] or s["delete"] or s["blocked"] or s["unknown"] or s["error"] or self.sources["issues"])


def build_plan(
    eff: dict[str, Any],
    base_dir: pathlib.Path,
    only_service: str | None = None,
    only_provider: str | None = None,
    prune: bool = False,
    with_levels: bool = True,
) -> Plan:
    services, errors = load_service_health(eff, base_dir)
    if errors:
        raise ValueError("; ".join(errors))
    if only_service:
        if not any(s["name"] == only_service for s in services):
            raise LookupError(f"no managed service named {only_service!r}")
        services = [s for s in services if s["name"] == only_service]
    ctx = Context(eff=eff, base_dir=base_dir, services=services, prune=prune)
    plans: list[ProviderPlan] = []
    for name, cls in REGISTRY.items():
        if only_provider and name != only_provider:
            continue
        provider = cls(ctx)
        if not provider.services():
            continue
        pp = ProviderPlan(provider)
        try:
            pp.changes = provider.diff(provider.read())
        except Blocked as b:
            pp.blocked = b.missing
            names = [s["name"] for s in provider.services()]
            pp.changes = [provider.change("blocked", "凭据", "缺少 " + "、".join(b.missing) + "：只能列出要核实的项", names)]
            pp.changes.extend(provider.preview())
        except VendorError as exc:
            pp.changes = [provider.change("error", f"{provider.title} API", str(exc), [s["name"] for s in provider.services()])]
        plans.append(pp)
    plan = Plan(plans, sources=source_report(eff, base_dir))
    if with_levels:
        plan.levels = _levels(eff, base_dir, only_service)
    return plan


def _levels(eff: dict[str, Any], base_dir: pathlib.Path, only: str | None) -> list[dict[str, Any]]:
    """The checkup view (doctor): target vs reached level per service."""
    from .doctor import diagnose

    try:
        report = diagnose(eff, base_dir, only=only)
    except Exception:  # the plan is still useful without the checkup
        return []
    return [
        {"name": s["name"], "kind": s["kind"], "tier": s["tier"], "origin": s.get("origin") or {"kind": "inline"}, "target_level": s["target_level"],
         "achieved_level": s["achieved_level"], "level_if_verified": s["level_if_verified"]}
        for s in report["services"]
    ]


def to_dict(plan: Plan) -> dict[str, Any]:
    return {
        "version": 1,
        "providers": [
            {"name": pp.provider.name, "title": pp.provider.title, "blocked": pp.blocked, "changes": [c.to_dict() for c in pp.changes]}
            for pp in plan.providers
        ],
        "summary": plan.summary(),
        "drift": plan.drift,
        "levels": plan.levels,
        "sources": plan.sources,
    }


def render_text(plan: Plan, head: str) -> str:
    lines = [head, ""]
    src = render_source_lines(plan.sources)
    if src:
        lines.extend([*src, ""])
    if not plan.providers:
        lines.append("没有需要服务商的声明：在 stack.yml 的 providers 或 health.yml 里声明用哪家服务。")
    for pp in plan.providers:
        lines.append(f"━━ {pp.provider.name} · {pp.provider.title}")
        for c in sorted(pp.changes, key=lambda c: ACTIONS.index(c.action)):
            svc = f"  [{', '.join(c.services)}]" if c.services and len(c.services) <= 4 else (f"  [{len(c.services)} 个服务]" if c.services else "")
            lines.append(f"  {_pad(ACTION_LABEL[c.action], 12)}{c.resource}" + (f"：{c.detail}" if c.detail else "") + svc)
        lines.append("")
    if plan.levels:
        lines.append("体检（等级）：")
        for lv in plan.levels:
            reached = lv["achieved_level"] or "未达到 L0"
            if lv["level_if_verified"] and lv["level_if_verified"] != lv["achieved_level"]:
                reached += f"（补齐凭据后最高可能 {lv['level_if_verified']}）"
            lines.append(f"  {lv['name']} [{lv['tier']} · {lv['kind']}] 目标 {lv['target_level']} · 当前 {reached} · 来源：{origin_label(lv.get('origin') or {})}")
        lines.append("  详情：keel-stack doctor")
        lines.append("")
    s = plan.summary()
    lines.append(
        f"计划：新建 {s['create']} · 修改 {s['update']} · 删除 {s['delete']} · 不再声明 {s['orphan']} · "
        f"需人工 {s['manual']} · 无法确认 {s['blocked'] + s['unknown']} · 出错 {s['error']} · 已就绪 {s['ok']}"
        + (f" · health.yml 来源问题 {len(plan.sources['issues'])}" if plan.sources["issues"] else "")
    )
    return "\n".join(lines)


def run_apply(plan: Plan) -> list[dict[str, Any]]:
    """Execute every write change in plan order. Returns per-change results."""
    results = []
    for pp in plan.providers:
        for c in pp.changes:
            if c.action not in WRITE_ACTIONS:
                continue
            try:
                pp.provider.apply(c)
                results.append({**c.to_dict(), "result": "done", "error": ""})
            except VendorError as exc:
                results.append({**c.to_dict(), "result": "failed", "error": str(exc)})
    return results


def confirm(n: int) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        answer = input(f"\n执行以上 {n} 项改动？输入 yes 确认：")
    except EOFError:
        return False
    return answer.strip().lower() == "yes"


def render_results(results: list[dict[str, Any]]) -> str:
    lines = ["", "执行结果："]
    for r in results:
        mark = "✅" if r["result"] == "done" else "❌"
        lines.append(f"  {mark} {ACTION_LABEL[r['action']]} {r['resource']}" + (f"：{r['error']}" if r["error"] else ""))
    done = sum(r["result"] == "done" for r in results)
    lines.append(f"完成 {done} 项，失败 {len(results) - done} 项。")
    return "\n".join(lines)


def to_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)
