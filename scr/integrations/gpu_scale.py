"""Backlog-driven GPU scale-out for a burst (plan 2026-11-10, phase 3.2).

The owner's target: 3500 questions sent in the same second while the GPU app
is at zero, every one answered within 8 minutes of acceptance, wake-up
included.  One cold container takes about 175 s to serve (measured on
``bdccoworking``, 2026-11-10); Modal's own autoscaler would add the second
container only once the first is serving and its inputs pass
``target_inputs``, three minutes later.  The dispatcher knows the backlog, so
it asks for every container it needs at once:

    N = ceil(backlog / (questions_per_container_per_second x drain_seconds))
    drain_seconds = deadline - cold_start - margin

clamped to ``[0, max_containers]``.  ``N <= 1`` asks for nothing: one container
is Modal's normal scale-from-zero.  A raise is renewed before its expiry while
the backlog holds and released (``0``) when the backlog is gone; the Modal side
also expires it on its own (an expiry guard that lives only while a raise stands,
``scale_control.run_expiry_guard``).

The port (``GpuScaler``) is owned here; the gateway adapter lives below and is
wired only by the dispatcher's composition root.
"""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Mapping, Protocol

import httpx

from scr.observability import log_metric, outbound_trace_headers

__all__ = ["BacklogScaleController", "GatewayGpuScaler", "GpuScaleSettings", "GpuScaler", "desired_containers", "run_scale_loop"]


@dataclass(frozen=True, slots=True)
class GpuScaleSettings:
    enabled: bool = False
    max_containers: int = 4
    #: Measured 2026-11-08: one L40S answers 5 full questions/s at 24 at once.
    questions_per_container_per_second: float = 5.0
    deadline_seconds: int = 480
    #: Measured 2026-11-10: the first cold start on ``bdccoworking`` took 175 s.
    cold_start_seconds: int = 180
    margin_seconds: int = 60
    hint_ttl_seconds: int = 600
    tick_seconds: float = 5.0
    request_timeout_seconds: float = 10.0
    #: Wave 3.3: ``0`` lets every replica send hints (the earlier behaviour);
    #: above it, one Redis lease of this length picks the replica that does.
    leader_lease_seconds: float = 0.0

    def __post_init__(self) -> None:
        if not (self.leader_lease_seconds == 0 or self.tick_seconds * 2 <= self.leader_lease_seconds <= 600):
            raise ValueError("RAVEN_GPU_SCALE_LEADER_LEASE_SECONDS must be 0 or 2 ticks..600")
        if not 1 <= self.max_containers <= 10:
            raise ValueError("RAVEN_GPU_SCALE_MAX_CONTAINERS must be 1..10")
        if not 0 < self.questions_per_container_per_second <= 1_000:
            raise ValueError("RAVEN_GPU_SCALE_QUESTIONS_PER_CONTAINER_PER_SECOND must be in (0, 1000]")
        if not 60 <= self.deadline_seconds <= 3_600:
            raise ValueError("RAVEN_GPU_SCALE_DEADLINE_SECONDS must be 60..3600")
        if not 0 <= self.cold_start_seconds < self.deadline_seconds:
            raise ValueError("RAVEN_GPU_SCALE_COLD_START_SECONDS must be below the deadline")
        if not 0 <= self.margin_seconds or self.deadline_seconds - self.cold_start_seconds - self.margin_seconds < 30:
            raise ValueError("the deadline must leave at least 30 s to drain after the cold start and margin")
        if not 30 <= self.hint_ttl_seconds <= 1_800:
            raise ValueError("RAVEN_GPU_SCALE_HINT_TTL_SECONDS must be 30..1800")
        if not 1 <= self.tick_seconds <= 60:
            raise ValueError("RAVEN_GPU_SCALE_TICK_SECONDS must be 1..60")
        if not 0 < self.request_timeout_seconds <= 30:
            raise ValueError("RAVEN_GPU_SCALE_REQUEST_TIMEOUT_SECONDS must be in (0, 30]")

    @property
    def drain_seconds(self) -> int:
        return self.deadline_seconds - self.cold_start_seconds - self.margin_seconds

    @classmethod
    def from_environment(cls, environ: Mapping[str, str]) -> "GpuScaleSettings":
        def read(name: str, default: str) -> str:
            return (environ.get(name) or default).strip()

        enabled = read("RAVEN_GPU_SCALE_ENABLED", "false").lower()
        if enabled not in {"true", "false"}:
            raise ValueError("RAVEN_GPU_SCALE_ENABLED must be true or false")
        return cls(
            enabled=enabled == "true",
            max_containers=int(read("RAVEN_GPU_SCALE_MAX_CONTAINERS", "4")),
            questions_per_container_per_second=float(read("RAVEN_GPU_SCALE_QUESTIONS_PER_CONTAINER_PER_SECOND", "5")),
            deadline_seconds=int(read("RAVEN_GPU_SCALE_DEADLINE_SECONDS", "480")),
            cold_start_seconds=int(read("RAVEN_GPU_SCALE_COLD_START_SECONDS", "180")),
            margin_seconds=int(read("RAVEN_GPU_SCALE_MARGIN_SECONDS", "60")),
            hint_ttl_seconds=int(read("RAVEN_GPU_SCALE_HINT_TTL_SECONDS", "600")),
            tick_seconds=float(read("RAVEN_GPU_SCALE_TICK_SECONDS", "5")),
            request_timeout_seconds=float(read("RAVEN_GPU_SCALE_REQUEST_TIMEOUT_SECONDS", "10")),
            leader_lease_seconds=float(read("RAVEN_GPU_SCALE_LEADER_LEASE_SECONDS", "0")),
        )


def desired_containers(backlog: int, settings: GpuScaleSettings) -> int:
    """Containers needed to drain ``backlog`` in time; 0 when one is enough."""

    if backlog <= 0:
        return 0
    per_container = settings.questions_per_container_per_second * settings.drain_seconds
    wanted = min(settings.max_containers, math.ceil(backlog / per_container))
    return wanted if wanted > 1 else 0


class GpuScaler(Protocol):
    """Ask the model service to keep ``min_containers`` warm for ``ttl_seconds``."""

    async def request(self, *, min_containers: int, ttl_seconds: int) -> bool: ...


class BacklogScaleController:
    """Turn the backlog into at most one scale request per change or renewal."""

    def __init__(
        self, *, settings: GpuScaleSettings, scaler: GpuScaler, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._settings = settings
        self._scaler = scaler
        self._clock = clock
        self._sent: int = 0
        self._sent_at: float | None = None

    async def tick(self, backlog: int) -> int | None:
        """Send a hint if one is due; returns the floor sent, else ``None``."""

        if not self._settings.enabled:
            return None
        # While work remains the floor never shrinks (the containers are
        # already warm and paid for); it is released only once the queue is empty.
        wanted = max(desired_containers(backlog, self._settings), self._sent) if backlog > 0 else 0
        now = self._clock()
        renew_due = (
            self._sent > 0 and self._sent_at is not None
            and now - self._sent_at >= self._settings.hint_ttl_seconds / 2
        )
        if wanted == self._sent and not (wanted > 0 and renew_due):
            return None
        ok = await self._scaler.request(min_containers=wanted, ttl_seconds=self._settings.hint_ttl_seconds)
        log_metric(
            "stage_end", stage="dispatch", outcome="success" if ok else "failure",
            count=wanted, retrieved_candidates=max(0, backlog),
            **({} if ok else {"error_code": "gpu_scale_request_failed"}),
        )
        if ok:
            self._sent, self._sent_at = wanted, now
            return wanted
        return None


class GatewayGpuScaler:
    """``POST <gateway>/v1/gpu/scale`` with the dispatcher's gateway credentials."""

    def __init__(
        self, *, gateway_url: str, headers_for: Callable[[bytes, str], dict[str, str]],
        timeout_seconds: float, http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._url = f"{gateway_url.rstrip('/')}/v1/gpu/scale"
        self._headers_for = headers_for
        self._timeout = timeout_seconds
        self._client = http_client or httpx.AsyncClient(follow_redirects=False)

    async def request(self, *, min_containers: int, ttl_seconds: int) -> bool:
        body = f'{{"min_containers":{int(min_containers)},"ttl_seconds":{int(ttl_seconds)}}}'.encode()
        headers = {"content-type": "application/json", **self._headers_for(body, self._url), **outbound_trace_headers()}
        try:
            response = await self._client.post(self._url, content=body, headers=headers, timeout=self._timeout)
        except httpx.HTTPError:
            return False
        return response.status_code == 200


async def run_scale_loop(
    controller: BacklogScaleController, *, backlog: Callable[[], Awaitable[int]], tick_seconds: float,
    is_leader: Callable[[], Awaitable[bool]] | None = None,
) -> None:
    """Read the backlog every ``tick_seconds`` and let the controller act; runs until cancelled.

    A failed backlog read or hint is skipped, never raised: scale-out is an
    optimisation on top of the durable queue, which still answers without it.
    """

    while True:
        try:
            # Wave 3.3: with several dispatcher replicas only the lease holder
            # sends hints, so two replicas never send different floors.
            if is_leader is None or await is_leader():
                await controller.tick(await backlog())
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - the queue keeps working without a hint
            log_metric("stage_failure", stage="dispatch", error_class=type(error).__name__, error_code="gpu_scale_tick_failed")
        await asyncio.sleep(tick_seconds)
