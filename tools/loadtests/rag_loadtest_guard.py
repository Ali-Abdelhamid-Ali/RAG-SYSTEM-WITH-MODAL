"""Pre-flight guard for the RAG load tests.

NOT EXECUTED -- requires an approved paid allocation.  No script in this
directory has ever been run against anything.

Why the guard exists
--------------------
The load tests drive the model gateway.  In this stack the gateway sits in
front of a GPU on Modal that bills by the second, and it is **not** in front of
the serving cost ledger: ``scr/model_cost_ledger.py`` is enforced in the
application's model clients, and the gateway reserves allocation units only
when ``RAVEN_EVALUATION_BUDGET_V2_ENABLED=true``
(``scr/gpu_modal/gateway/app.py:531-532``).  A gateway-direct load test
therefore reserves nothing anywhere, and the paid budget is already spent
(CLAUDE.md section 2.1).  Pointed at the live app by mistake, a load test would
burn money in minutes with no guard noticing.

So every run must, before Locust spawns a single user:

1. name its target explicitly (``RAG_LOADTEST_TARGET``) -- there is no default;
2. not look like a Modal URL, unless a *second* confirmation echoes the exact
   host (``RAG_LOADTEST_CONFIRM_MODAL_HOST``) -- a boolean would be too easy to
   leave set;
3. carry a separate acknowledgement (``RAG_LOADTEST_ACKNOWLEDGE``) whose value
   is an exact phrase, because the target check cannot see through a gateway
   to the paid GPU behind it;
4. declare a bounded duration and the most the operator accepts to spend; and
5. print the estimated cost before starting, refusing when the estimate exceeds
   the declared ceiling.

This module is pure: it imports nothing from Locust, opens no socket, reads no
file and mutates nothing.  ``test/tools/loadtests/test_rag_loadtest_guard.py``
proves each refusal.  Secret values (the gateway API key) are checked for
presence only and are never rendered.
"""

from __future__ import annotations

import ipaddress
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

NOT_EXECUTED_LABEL = "NOT EXECUTED -- requires an approved paid allocation"

TARGET_ENV = "RAG_LOADTEST_TARGET"
ACKNOWLEDGE_ENV = "RAG_LOADTEST_ACKNOWLEDGE"
ACKNOWLEDGE_PHRASE = "I-HAVE-AN-APPROVED-PAID-ALLOCATION"
MODAL_CONFIRM_ENV = "RAG_LOADTEST_CONFIRM_MODAL_HOST"
RUN_TIME_ENV = "RAG_LOADTEST_RUN_TIME_SECONDS"
MAX_COST_ENV = "RAG_LOADTEST_MAX_COST_USD"
GPU_CONTAINERS_ENV = "RAG_LOADTEST_GPU_CONTAINERS"
SCALEDOWN_ENV = "RAG_LOADTEST_SCALEDOWN_WINDOW_SECONDS"
API_KEY_ENV = "RAG_LOADTEST_GATEWAY_API_KEY"

#: Published L4 rate, GPU only, checked 2026-10-04
#: (docs/implementation/unified-rag-plan.md:296).  Price-list arithmetic,
#: not a bill.
L4_USD_PER_SECOND = 0.000222
#: ``scaledown_window_seconds`` default: a container stays up this long after
#: the last request (scr/gpu_modal/query_path_inference/config.py:115).
DEFAULT_SCALEDOWN_WINDOW_SECONDS = 600
#: The only cold-start-like observations in the tree, neither measured for
#: this purpose (docs/modal-warm-floor-tradeoff.md section 4).  The estimate
#: uses the larger one as its upper end and says so.
COLD_START_OBSERVATIONS_SECONDS = (70.610, 160.791)
#: ``max_containers=1`` is enforced unconditionally today
#: (scr/gpu_modal/query_path_inference/deployment.py:92-93).
DEFAULT_GPU_CONTAINERS = 1

#: Never a load-test target, with no override: the university's database
#: server named in docs/implementation/modular-monolith-plan-20261005.md:15.
#: University assets are read-only and are never contacted (CLAUDE.md 1.2).
FORBIDDEN_HOSTS = frozenset({"72.60.94.29"})

COST_EXCLUSIONS = (
    "Modal CPU and memory (the container's requested CPU/RAM is not configured, so unknown)",
    "any Modal region multiplier",
    "the warm floor's own continuous cost outside this run (about $0.80/hour while deployed)",
    "gateway, application, database and Redis infrastructure",
)


@dataclass(frozen=True)
class Target:
    url: str
    scheme: str
    host: str
    port: int | None
    looks_like_modal: bool
    is_loopback: bool


@dataclass(frozen=True)
class CostEstimate:
    """GPU-seconds a run keeps billed, and their price-list cost."""

    run_time_seconds: int
    containers: int
    scaledown_window_seconds: int
    gpu_seconds_low: float
    gpu_seconds_high: float
    usd_low: float
    usd_high: float
    exclusions: tuple[str, ...] = COST_EXCLUSIONS


@dataclass(frozen=True)
class Preflight:
    refusals: tuple[str, ...]
    report: tuple[str, ...]
    target: Target | None = None
    run_time_seconds: int | None = None
    estimate: CostEstimate | None = field(default=None)

    @property
    def ok(self) -> bool:
        return not self.refusals


def looks_like_modal(host: str) -> bool:
    """Conservative: any DNS label mentioning ``modal`` counts.

    Modal web endpoints are served under ``*.modal.run``; a deployment may also
    front them with its own name.  Flagging any label containing ``modal``
    errs towards asking for the second confirmation, never towards skipping it.
    """

    labels = host.lower().rstrip(".").split(".")
    return any("modal" in label for label in labels)


def parse_target(raw: str | None) -> tuple[Target | None, str | None]:
    """Return ``(target, None)`` or ``(None, refusal)`` for an explicit base URL."""

    if raw is None or not raw.strip():
        return None, f"{TARGET_ENV} is required: name the gateway base URL explicitly; there is no default"
    text = raw.strip()
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"}:
        return None, f"{TARGET_ENV} must be an http(s) URL"
    if not parts.hostname:
        return None, f"{TARGET_ENV} has no host"
    if parts.username or parts.password:
        return None, f"{TARGET_ENV} must not carry credentials; use {API_KEY_ENV}"
    if parts.query or parts.fragment:
        return None, f"{TARGET_ENV} must be a base URL without query or fragment"
    if parts.path not in {"", "/"}:
        return None, f"{TARGET_ENV} must be the gateway base URL, without a path"
    try:
        port = parts.port
    except ValueError:
        return None, f"{TARGET_ENV} has an invalid port"
    host = parts.hostname.lower()
    try:
        is_loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        is_loopback = host == "localhost"
    return Target(
        url=text.rstrip("/"),
        scheme=parts.scheme,
        host=host,
        port=port,
        looks_like_modal=looks_like_modal(host),
        is_loopback=is_loopback,
    ), None


def _positive_int(environ: Mapping[str, str], name: str) -> tuple[int | None, str | None]:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return None, f"{name} is required"
    try:
        value = int(raw.strip())
    except ValueError:
        return None, f"{name} must be a whole number"
    if value <= 0:
        return None, f"{name} must be positive"
    return value, None


def _positive_float(environ: Mapping[str, str], name: str) -> tuple[float | None, str | None]:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return None, f"{name} is required"
    try:
        value = float(raw.strip())
    except ValueError:
        return None, f"{name} must be a number"
    if not math.isfinite(value) or value <= 0:
        return None, f"{name} must be a positive finite number"
    return value, None


def estimate_cost(
    run_time_seconds: int,
    *,
    containers: int = DEFAULT_GPU_CONTAINERS,
    scaledown_window_seconds: int = DEFAULT_SCALEDOWN_WINDOW_SECONDS,
) -> CostEstimate:
    """GPU time a run keeps billed: the run, the scale-down tail, and a cold start.

    Modal bills container seconds, not calls (CLAUDE.md 2.3), so the estimate
    is wall-clock based and independent of how many requests succeed.  The low
    end assumes a warm container; the high end adds the larger of the two
    cold-start observations.  It covers GPU only, at a published price.
    """

    if run_time_seconds <= 0 or containers <= 0 or scaledown_window_seconds < 0:
        raise ValueError("run time and containers must be positive; scale-down window non-negative")
    low = float(run_time_seconds + scaledown_window_seconds) * containers
    high = low + max(COLD_START_OBSERVATIONS_SECONDS) * containers
    return CostEstimate(
        run_time_seconds=run_time_seconds,
        containers=containers,
        scaledown_window_seconds=scaledown_window_seconds,
        gpu_seconds_low=low,
        gpu_seconds_high=high,
        usd_low=low * L4_USD_PER_SECOND,
        usd_high=high * L4_USD_PER_SECOND,
    )


def render_estimate(estimate: CostEstimate) -> tuple[str, ...]:
    return (
        "Estimated GPU cost of this run (price-list arithmetic, NOT a bill, NOT a measurement):",
        f"  GPU containers: {estimate.containers}; run {estimate.run_time_seconds} s"
        f" + scale-down tail {estimate.scaledown_window_seconds} s"
        f" (+ up to {max(COLD_START_OBSERVATIONS_SECONDS):.3f} s cold start, unmeasured)",
        f"  GPU-seconds: {estimate.gpu_seconds_low:,.0f} .. {estimate.gpu_seconds_high:,.0f}",
        f"  At ${L4_USD_PER_SECOND}/s (L4, GPU only, checked 2026-10-04):"
        f" ${estimate.usd_low:.2f} .. ${estimate.usd_high:.2f}",
        "  Not included: " + "; ".join(estimate.exclusions),
        "  This run reserves nothing in scr/model_cost_ledger.py: the gateway is not behind it.",
    )


def preflight(environ: Mapping[str, str], *, scenario: str, scenario_lines: tuple[str, ...] = ()) -> Preflight:
    """Evaluate every safeguard and collect every refusal, not just the first."""

    refusals: list[str] = []
    report: list[str] = [f"RAG load test '{scenario}' -- {NOT_EXECUTED_LABEL}."]

    target, problem = parse_target(environ.get(TARGET_ENV))
    if problem:
        refusals.append(problem)
    if target is not None:
        report.append(f"Target: {target.scheme}://{target.host}{'' if target.port is None else f':{target.port}'}")
        if target.host in FORBIDDEN_HOSTS:
            refusals.append(f"{target.host} is a university asset and is never a load-test target (CLAUDE.md 1.2)")
        if target.looks_like_modal:
            confirmed = environ.get(MODAL_CONFIRM_ENV, "").strip().lower()
            if confirmed != target.host:
                refusals.append(
                    f"target {target.host} looks like a Modal (paid GPU) URL; set {MODAL_CONFIRM_ENV} "
                    "to exactly that host name as a second, separate confirmation"
                )

    if environ.get(ACKNOWLEDGE_ENV, "").strip() != ACKNOWLEDGE_PHRASE:
        refusals.append(
            f"{ACKNOWLEDGE_ENV} must be exactly {ACKNOWLEDGE_PHRASE}: even a local target may front a paid GPU, "
            "and the target check cannot see through the gateway"
        )
    if not environ.get(API_KEY_ENV, "").strip():
        refusals.append(f"{API_KEY_ENV} is required (its value is never printed)")

    run_time, problem = _positive_int(environ, RUN_TIME_ENV)
    if problem:
        refusals.append(problem + " (a bounded duration is what makes the cost estimate finite)")
    max_cost, problem = _positive_float(environ, MAX_COST_ENV)
    if problem:
        refusals.append(problem + " (the most this run may spend, in USD, declared by the operator)")

    containers = DEFAULT_GPU_CONTAINERS
    if environ.get(GPU_CONTAINERS_ENV, "").strip():
        containers, problem = _positive_int(environ, GPU_CONTAINERS_ENV)
        if problem:
            refusals.append(problem)
            containers = None
    scaledown = DEFAULT_SCALEDOWN_WINDOW_SECONDS
    if environ.get(SCALEDOWN_ENV, "").strip():
        scaledown, problem = _positive_int(environ, SCALEDOWN_ENV)
        if problem:
            refusals.append(problem)
            scaledown = None

    report.extend(scenario_lines)
    estimate = None
    if run_time is not None and containers is not None and scaledown is not None:
        estimate = estimate_cost(run_time, containers=containers, scaledown_window_seconds=scaledown)
        report.extend(render_estimate(estimate))
        if max_cost is not None and estimate.usd_high > max_cost:
            refusals.append(
                f"estimated upper cost ${estimate.usd_high:.2f} exceeds {MAX_COST_ENV}=${max_cost:.2f}"
            )
    return Preflight(
        refusals=tuple(refusals),
        report=tuple(report),
        target=target,
        run_time_seconds=run_time,
        estimate=estimate,
    )


def host_matches(declared: Target, locust_host: str | None) -> str | None:
    """Refusal text when Locust's ``--host`` differs from the declared target."""

    if locust_host is None or not locust_host.strip():
        return f"pass --host equal to {TARGET_ENV}; Locust has no host"
    actual, problem = parse_target(locust_host)
    if problem or actual is None:
        return f"--host is not a valid base URL: {problem}"
    if (actual.scheme, actual.host, actual.port) != (declared.scheme, declared.host, declared.port):
        return f"--host does not match {TARGET_ENV}; refusing to load a target nobody declared"
    return None


def run_time_matches(declared_seconds: int, locust_run_time: object) -> str | None:
    """Refusal text unless Locust was given exactly the declared ``--run-time``."""

    if not isinstance(locust_run_time, int) or locust_run_time != declared_seconds:
        return (
            f"pass --run-time {declared_seconds}s (equal to {RUN_TIME_ENV}); the cost estimate assumes it "
            "and an unbounded run has no estimate"
        )
    return None
