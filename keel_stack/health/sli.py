"""Backend-neutral SLI representation and the alerting / health-state policy.

SLIs reference *contract signals* (see docs/health-contract.md section 3), never a
metric name or query language. Adapters (``keel_stack/health/adapters``) compile
them. Shapes borrow from OpenSLO v1:

- ``ratio``: OpenSLO ``ratioMetric`` (counter: true) with ``bad`` and ``total``
- ``latency``: ratio of requests whose duration is <= ``threshold`` seconds
  (OpenSLO objective ``op: lte``, ``value``)
- ``probe``: share of successful probe samples over time
- ``freshness``: age of the last success vs ``max_age``. It has no error budget,
  so it is threshold-based and not burn-rate alerted.

The burn-rate policy follows the Google SRE Workbook (ch. 5, "Alerting on SLOs")
multiwindow, multi-burn-rate method as implemented by Sloth:

=========== =========== ============ ========================== =======
name        long window short window error budget consumed      class
=========== =========== ============ ========================== =======
page-fast   1h          5m           2%                         page
page-slow   6h          30m          5%                         page
ticket-fast 1d          2h           10%                        ticket
ticket-slow 3d          6h           10%                        ticket
=========== =========== ============ ========================== =======

factor = budget_consumed * slo_window / long_window. That is 14.4 / 6 / 3 / 1 for
a 30d window.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .model import duration_seconds

# Contract signal names (docs/health-contract.md section 3)
SIG_REQUESTS = "http.server.requests"
SIG_REQUEST_DURATION = "http.server.request.duration"
SIG_PROBE = "probe.success"
SIG_DEPENDENCY = "dependency.requests"
SIG_HEARTBEAT = "heartbeat.last_success"

LEVEL_ORDER = {"L0": 0, "L1": 1, "L2": 2, "L3": 3}

# Health state values. Numeric order is severity order, so a service's
# state is the max over its SLI statuses.
STATE_HEALTHY = 0
STATE_DEGRADED = 1
STATE_UNKNOWN = 2
STATE_UNHEALTHY = 3
STATE_NAMES = {STATE_HEALTHY: "healthy", STATE_DEGRADED: "degraded", STATE_UNKNOWN: "unknown", STATE_UNHEALTHY: "unhealthy"}


@dataclass(frozen=True)
class BurnWindow:
    name: str
    long: str
    short: str
    budget_consumed: float
    alert_class: str  # page | ticket

    def factor(self, slo_window_seconds: int) -> float:
        return self.budget_consumed * slo_window_seconds / duration_seconds(self.long)


BURN_WINDOWS: tuple[BurnWindow, ...] = (
    BurnWindow("page-fast", "1h", "5m", 0.02, "page"),
    BurnWindow("page-slow", "6h", "30m", 0.05, "page"),
    BurnWindow("ticket-fast", "1d", "2h", 0.10, "ticket"),
    BurnWindow("ticket-slow", "3d", "6h", 0.10, "ticket"),
)
RATE_WINDOWS: tuple[str, ...] = ("5m", "30m", "1h", "2h", "6h", "1d", "3d")

# Alert level = f(tier, alert class, dimension).
_BASE_LEVEL = {
    "page": {"critical": 0, "standard": 1, "best-effort": 2},
    "ticket": {"critical": 1, "standard": 2, "best-effort": 3},
}
# How much less urgent a dimension is than losing availability / serving errors.
_DIMENSION_SHIFT = {"availability": 0, "errors": 0, "latency": 1, "dependency-critical": 1, "dependency": 2}
_LEVELS = ("P0", "P1", "P2")


def alert_level(tier: str, alert_class: str, dimension: str, critical_dependency: bool = False) -> str | None:
    """Return P0 / P1 / P2, or None when this combination should not alert."""
    key = dimension
    if dimension == "dependency":
        key = "dependency-critical" if critical_dependency else "dependency"
    idx = _BASE_LEVEL[alert_class][tier] + _DIMENSION_SHIFT[key]
    return _LEVELS[idx] if idx < len(_LEVELS) else None


def freshness_level(tier: str) -> str:
    return "P2" if tier == "best-effort" else "P1"


@dataclass(frozen=True)
class SLI:
    service: str
    slo: str            # unique id within the service, e.g. "errors", "dependency-postgres-main"
    dimension: str      # availability | errors | latency | dependency | freshness
    kind: str           # ratio | latency | probe | freshness
    signal: str         # contract signal name
    filters: tuple[tuple[str, str], ...] = ()
    bad: tuple[tuple[str, str], ...] = ()   # ratio: label filters selecting bad events
    target: float | None = None             # objective (fraction); None for freshness
    threshold: float | None = None          # latency: seconds; freshness: max age seconds
    required: bool = True                   # counts as unknown when its signal is missing
    state_cap: int = STATE_UNHEALTHY        # dependency SLIs can at most degrade the service
    critical_dependency: bool = False
    extra: dict[str, Any] = field(default_factory=dict, compare=False, hash=False)

    @property
    def budget(self) -> float:
        return 1.0 - float(self.target or 0)


def build_slis(svc: dict[str, Any], probes_supported: bool = True) -> list[SLI]:
    """Translate a resolved service contract into backend-neutral SLIs."""
    name = svc["name"]
    level = LEVEL_ORDER[svc["level"]]
    objs = svc["slo"]["objectives"]
    out: list[SLI] = []

    probe = "readiness" if "readiness" in svc["probes"] else ("liveness" if "liveness" in svc["probes"] else "")
    if probe and probes_supported:
        out.append(
            SLI(
                service=name, slo="availability", dimension="availability", kind="probe", signal=SIG_PROBE,
                filters=(("probe", probe),), target=objs["availability"]["target"],
            )
        )
    if level >= 1:
        out.append(
            SLI(
                service=name, slo="errors", dimension="errors", kind="ratio", signal=SIG_REQUESTS,
                bad=(("status_class", "5xx"),), target=objs["errors"]["target"],
            )
        )
        out.append(
            SLI(
                service=name, slo="latency", dimension="latency", kind="latency", signal=SIG_REQUEST_DURATION,
                target=objs["latency"]["target"], threshold=objs["latency"]["value"],
            )
        )
    for dep in svc["dependencies"]:
        common = dict(
            service=name, dimension="dependency", target=dep["target"], state_cap=STATE_DEGRADED,
            critical_dependency=dep["critical"],
        )
        out.append(
            SLI(
                slo=f"dependency-{dep['name']}", kind="ratio", signal=SIG_DEPENDENCY,
                filters=(("dependency", dep["name"]),), bad=(("outcome", "error"),),
                required=level >= 2, extra={"dependency": dep["name"]}, **common,
            )
        )
        if dep["probe"] and probes_supported:
            out.append(
                SLI(
                    slo=f"dependency-{dep['name']}-probe", kind="probe", signal=SIG_PROBE,
                    filters=(("probe", "dependency"), ("dependency", dep["name"])),
                    extra={"dependency": dep["name"]}, **common,
                )
            )
    for hb in svc["heartbeats"]:
        out.append(
            SLI(
                service=name, slo=f"heartbeat-{hb['name']}", dimension="freshness", kind="freshness",
                signal=SIG_HEARTBEAT, filters=(("job_name", hb["name"]),), threshold=float(hb["max_age_seconds"]),
                required=level >= 2, state_cap=STATE_DEGRADED,
            )
        )
    return out
