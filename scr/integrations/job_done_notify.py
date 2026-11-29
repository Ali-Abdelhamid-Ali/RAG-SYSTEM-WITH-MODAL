"""Job-done notification: wake a held mobile wait as soon as its job ends (capacity review B2/B10, 2026-11-10).

A held ``POST /v1/assistant/ask`` (and a long-polled ``GET /v1/assistant/
turns/{id}?wait=``) re-reads its job row on a growing backoff until the job
ends.  This module lets the dispatcher say "job ``<id>`` ended" over Redis
pub/sub, so the waiter re-reads the row at once instead of at its next poll:

* ``JobDonePublisher`` -- the dispatcher's port.  ``publish(job_id)`` is
  called only AFTER the job's final state (``JOB_DONE_STATES``) is committed,
  and it never raises: a Redis error is logged and dropped.
* ``JobDoneWaiter`` -- the API's port.  ``subscribe(job_id)`` is an async
  context manager whose ``JobDoneSignal.wait(seconds)`` returns ``True`` early
  when the job's message arrives, ``False`` when the seconds pass.

The message is only a hint.  The database row stays the authority: the
waiter always re-reads it, a spurious message costs one read, and a lost,
late or never-sent message (Redis down, publisher off, a worker that died
between commit and publish) only falls back to today's polling.

The Redis adapters:

* ``RedisJobDonePublisher`` -- ``PUBLISH <prefix><job_id> 1`` bounded by
  ``publish_timeout_seconds``.
* ``RedisJobDoneListener`` -- ONE pub/sub connection per process
  (``PSUBSCRIBE <prefix>*``), started lazily on the running event loop, that
  sets the local event of every waiter of that job.  3500 held asks are 3500
  in-process events and one Redis connection, never 3500 subscriptions.  When
  the connection drops it reconnects after ``reconnect_seconds``; meanwhile
  every wait simply times out into the next poll.

=========================================  ==========  =====================================
Variable                                   Default     Meaning
=========================================  ==========  =====================================
``JOB_DONE_NOTIFY_ENABLED``                true        publish and listen (false: polling only)
``JOB_DONE_NOTIFY_CHANNEL_PREFIX``         job_done:   the channel is ``<prefix><job_id>``
``JOB_DONE_NOTIFY_PUBLISH_TIMEOUT_SECONDS`` 1          the longest one publish may take (0.05..10)
``JOB_DONE_NOTIFY_RECONNECT_SECONDS``      5           the listener's pause before reconnecting (0.1..300)
=========================================  ==========  =====================================

Settings are read once (``JobDoneNotifySettings.from_environment``) in the
composition roots (``assistant_mobile/composition.py`` for the API,
``raven_job_service.run_native_raven_dispatcher`` for the worker), which build
the adapters over the chat Redis (``RAVEN_CHAT_REDIS_URL``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from scr.shared.env_flags import strict_boolean
from scr.telemetry.redis import ObservedRedis
from scr.telemetry.otel import get_provider
from scr.operational_metrics import metrics_active
from scr.observability import SafeStageTimer

__all__ = [
    "JOB_DONE_STATES",
    "JobDoneListenerUnavailable",
    "JobDoneNotifySettings",
    "JobDonePublisher",
    "JobDoneSignal",
    "JobDoneWaiter",
    "RedisJobDoneListener",
    "RedisJobDonePublisher",
    "job_done_channel",
    "redis_client",
]

LOGGER = logging.getLogger(__name__)

#: The job states after which a job never changes again: the dispatcher
#: publishes on reaching one of them (``assistant_mobile.contract.
#: TERMINAL_JOB_STATES`` is the same set; a test keeps them equal).
JOB_DONE_STATES: frozenset[str] = frozenset({"delivered", "failed", "uncertain"})

_PREFIX = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _number(env: Mapping[str, str], name: str, default: float, low: float, high: float) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        raise RuntimeError(f"{name} must be a number") from None
    if not low <= value <= high:
        raise RuntimeError(f"{name} must be between {low} and {high}")
    return value


@dataclass(frozen=True, slots=True)
class JobDoneNotifySettings:
    enabled: bool = True
    channel_prefix: str = "job_done:"
    publish_timeout_seconds: float = 1.0
    reconnect_seconds: float = 5.0

    def __post_init__(self) -> None:
        if not isinstance(self.channel_prefix, str) or not _PREFIX.fullmatch(self.channel_prefix):
            raise RuntimeError("JOB_DONE_NOTIFY_CHANNEL_PREFIX must be 1..64 of A-Z a-z 0-9 _ . : -")
        if not 0.05 <= self.publish_timeout_seconds <= 10:
            raise RuntimeError("JOB_DONE_NOTIFY_PUBLISH_TIMEOUT_SECONDS must be between 0.05 and 10")
        if not 0.1 <= self.reconnect_seconds <= 300:
            raise RuntimeError("JOB_DONE_NOTIFY_RECONNECT_SECONDS must be between 0.1 and 300")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "JobDoneNotifySettings":
        env = os.environ if environ is None else environ
        return cls(
            enabled=strict_boolean("JOB_DONE_NOTIFY_ENABLED", env.get("JOB_DONE_NOTIFY_ENABLED"), default=True),
            channel_prefix=(env.get("JOB_DONE_NOTIFY_CHANNEL_PREFIX") or "").strip() or "job_done:",
            publish_timeout_seconds=_number(env, "JOB_DONE_NOTIFY_PUBLISH_TIMEOUT_SECONDS", 1.0, 0.05, 10.0),
            reconnect_seconds=_number(env, "JOB_DONE_NOTIFY_RECONNECT_SECONDS", 5.0, 0.1, 300.0),
        )


def job_done_channel(prefix: str, job_id: UUID) -> str:
    """The one channel of a job: ``<prefix><job_id>``."""

    return f"{prefix}{job_id}"


# -- ports ------------------------------------------------------------------------


@runtime_checkable
class JobDonePublisher(Protocol):
    async def publish(self, job_id: UUID) -> None:
        """Announce that ``job_id`` reached a final state (already committed).  Never raises."""
        ...


@runtime_checkable
class JobDoneSignal(Protocol):
    async def wait(self, seconds: float) -> bool:
        """``True`` as soon as the job's message arrives, ``False`` after ``seconds``."""
        ...


@runtime_checkable
class JobDoneWaiter(Protocol):
    def subscribe(self, job_id: UUID) -> AbstractAsyncContextManager[JobDoneSignal]:
        """Listen for one job while the context is open (open it BEFORE reading the job)."""
        ...


class JobDoneListenerUnavailable(RuntimeError):
    """The listener cannot run here (no running asyncio loop)."""


# -- Redis adapters ---------------------------------------------------------------


def redis_client(redis_url: str, *, pubsub: bool = False) -> Any:
    """A ``redis.asyncio`` client; the pub/sub one has no read timeout (it idles on purpose)."""

    import redis.asyncio as redis

    if pubsub:
        return ObservedRedis(redis.from_url(redis_url, socket_connect_timeout=3, socket_keepalive=True, health_check_interval=30), timer_factory=SafeStageTimer.begin, enabled=lambda: metrics_active() or get_provider() is not None)
    return ObservedRedis(redis.from_url(redis_url, socket_connect_timeout=3, socket_timeout=3), timer_factory=SafeStageTimer.begin, enabled=lambda: metrics_active() or get_provider() is not None)


class RedisJobDonePublisher:
    """``JobDonePublisher`` over ``PUBLISH``; a Redis failure is a warning, never an error."""

    def __init__(self, settings: JobDoneNotifySettings, client: Any) -> None:
        self._settings = settings
        self._client = client

    async def publish(self, job_id: UUID) -> None:
        try:
            await asyncio.wait_for(
                self._client.publish(job_done_channel(self._settings.channel_prefix, job_id), "1"),
                timeout=self._settings.publish_timeout_seconds,
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - a lost hint only means the waiter polls
            LOGGER.warning("job_done_publish_failed job_id=%s error_type=%s", job_id, type(error).__name__)

    async def close(self) -> None:
        with suppress(Exception):
            await self._client.aclose()


class _EventSignal:
    def __init__(self, event: asyncio.Event) -> None:
        self._event = event

    async def wait(self, seconds: float) -> bool:
        if seconds <= 0:
            woke = self._event.is_set()
        else:
            try:
                await asyncio.wait_for(self._event.wait(), timeout=seconds)
                woke = True
            except TimeoutError:
                woke = False
        # Cleared, so a message that did not end the wait (the row still
        # reads in progress) cannot turn the next wait into a busy loop.
        self._event.clear()
        return woke


class RedisJobDoneListener:
    """``JobDoneWaiter``: one ``PSUBSCRIBE <prefix>*`` per process, fanned out to in-process events."""

    def __init__(self, settings: JobDoneNotifySettings, client_factory: Callable[[], Any]) -> None:
        self._settings = settings
        self._client_factory = client_factory
        self._waiters: dict[UUID, set[asyncio.Event]] = {}
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        #: Whether the pattern subscription is live (a test and the logs read it).
        self.connected = False

    @asynccontextmanager
    async def subscribe(self, job_id: UUID) -> AsyncIterator[JobDoneSignal]:
        self._ensure_running()
        event = asyncio.Event()
        self._waiters.setdefault(job_id, set()).add(event)
        try:
            yield _EventSignal(event)
        finally:
            events = self._waiters.get(job_id)
            if events is not None:
                events.discard(event)
                if not events:
                    self._waiters.pop(job_id, None)

    @property
    def waiting(self) -> int:
        """How many waits are open in this process."""

        return sum(len(events) for events in self._waiters.values())

    def _ensure_running(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            raise JobDoneListenerUnavailable("no running asyncio loop") from None
        if self._task is not None and not self._task.done() and self._loop is loop:
            return
        self._loop = loop
        self._task = loop.create_task(self._run(), name="job-done-listener")

    def notify(self, job_id: UUID) -> None:
        """Wake every local waiter of ``job_id`` (the listener calls it per message)."""

        for event in tuple(self._waiters.get(job_id, ())):
            event.set()

    def _dispatch(self, message: Any) -> None:
        if not isinstance(message, dict) or message.get("type") != "pmessage":
            return
        channel = message.get("channel")
        if isinstance(channel, bytes):
            channel = channel.decode("utf-8", "replace")
        prefix = self._settings.channel_prefix
        if not isinstance(channel, str) or not channel.startswith(prefix):
            return
        try:
            job_id = UUID(channel[len(prefix):])
        except ValueError:
            return
        self.notify(job_id)

    async def _run(self) -> None:
        pattern = f"{self._settings.channel_prefix}*"
        while True:
            client = None
            pubsub = None
            try:
                client = self._client_factory()
                pubsub = client.pubsub(ignore_subscribe_messages=True)
                await pubsub.psubscribe(pattern)
                self.connected = True
                LOGGER.info("job_done_listener_subscribed pattern=%s", pattern)
                async for message in pubsub.listen():
                    self._dispatch(message)
                raise ConnectionError("job-done subscription ended")
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - waits fall back to polling until it is back
                LOGGER.warning("job_done_listener_unavailable error_type=%s", type(error).__name__)
            finally:
                self.connected = False
                if pubsub is not None:
                    with suppress(Exception):
                        await pubsub.aclose()
                if client is not None:
                    with suppress(Exception):
                        await client.aclose()
            await asyncio.sleep(self._settings.reconnect_seconds)

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is None or task.done():
            return
        if self._loop is not asyncio.get_running_loop():
            return
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
