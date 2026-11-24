"""Plan 2026-11-23, Part 4: the replay store's nonce write waits, retries idempotently, and fails as unavailable.

A fake Redis client stands in for ``SET key value NX GET EX ttl``: it can time
out *after* storing (the reply was lost), time out before storing, or answer.
"""

from __future__ import annotations

import asyncio

import pytest

from scr.shared.service_auth import (
    REPLAY_DEADLINE_MARGIN_SECONDS,
    RedisReplayStore,
    ReplayStoreSettings,
    ReplayStoreUnavailable,
    ServiceAuthConfigurationError,
)


class _Redis:
    """``script`` lists one outcome per call: ``"ok"``, ``"timeout"``, ``"lost-reply"`` or ``"broken"``."""

    def __init__(self, script=(), *, stored: dict | None = None) -> None:
        self.script = list(script)
        self.stored = dict(stored or {})
        self.calls: list[tuple] = []

    async def set(self, name, value, *, nx, get, ex):
        assert nx is True and get is True and ex > 0
        self.calls.append((name, value))
        outcome = self.script.pop(0) if self.script else "ok"
        if outcome == "timeout":
            raise TimeoutError
        if outcome == "broken":
            raise ConnectionError("reset")
        previous = self.stored.get(name)
        if previous is None:
            self.stored[name] = value
        if outcome == "lost-reply":
            raise TimeoutError
        return previous


def _store(client, **settings) -> RedisReplayStore:
    async def no_sleep(_seconds):
        return None

    return RedisReplayStore(client, settings=ReplayStoreSettings(**settings), sleep=no_sleep)


def _consume(store, **kwargs):
    return asyncio.run(store.consume(key="k", ttl_seconds=420, **kwargs))


def test_a_first_use_is_accepted_in_one_atomic_write() -> None:
    client = _Redis()
    assert _consume(_store(client)) is True
    assert len(client.calls) == 1


def test_a_timeout_is_retried_and_the_second_attempt_is_accepted() -> None:
    client = _Redis(["timeout", "ok"])
    assert _consume(_store(client)) is True
    assert len(client.calls) == 2


def test_a_write_whose_reply_was_lost_is_accepted_on_retry_not_mistaken_for_a_replay() -> None:
    client = _Redis(["lost-reply", "ok"])
    assert _consume(_store(client)) is True
    first, second = client.calls
    assert first == second, "every attempt writes the same token"


def test_a_real_replay_is_refused_without_a_retry() -> None:
    client = _Redis(stored={"raven:service-auth:nonce:v1:k": "someone-else"})
    assert _consume(_store(client)) is False
    assert len(client.calls) == 1


def test_three_failed_attempts_are_unavailable_never_a_replay() -> None:
    client = _Redis(["timeout", "broken", "timeout"])
    with pytest.raises(ReplayStoreUnavailable) as caught:
        _consume(_store(client))
    assert caught.value.attempts == 3 and len(client.calls) == 3


def test_retries_follow_the_setting() -> None:
    client = _Redis(["timeout", "timeout"])
    with pytest.raises(ReplayStoreUnavailable):
        _consume(_store(client, retries=1))
    assert len(client.calls) == 2


def test_an_error_redis_answered_is_not_retried() -> None:
    class _Denied(_Redis):
        async def set(self, *args, **kwargs):
            self.calls.append(args)
            raise ValueError("NOPERM")

    client = _Denied()
    with pytest.raises(ValueError):
        _consume(_store(client))
    assert len(client.calls) == 1


def test_no_attempt_starts_when_the_callers_deadline_leaves_too_little_time() -> None:
    clock = [100.0]
    client = _Redis()
    store = RedisReplayStore(client, settings=ReplayStoreSettings(), clock=lambda: clock[0])
    with pytest.raises(ReplayStoreUnavailable) as caught:
        asyncio.run(store.consume(key="k", ttl_seconds=420, deadline=100.0 + REPLAY_DEADLINE_MARGIN_SECONDS + 0.2))
    assert caught.value.attempts == 0 and client.calls == []


def test_an_attempt_is_shortened_to_the_callers_deadline(monkeypatch) -> None:
    import time

    import scr.shared.service_auth as module

    seen: list[float] = []
    original = asyncio.wait_for

    async def recording_wait_for(awaitable, timeout):
        seen.append(timeout)
        return await original(awaitable, timeout=0.01)

    class _Slow(_Redis):
        async def set(self, *args, **kwargs):
            self.calls.append(args)
            await asyncio.sleep(10)

    monkeypatch.setattr(module.asyncio, "wait_for", recording_wait_for)
    with pytest.raises(ReplayStoreUnavailable):
        asyncio.run(_store(_Slow(), retries=0).consume(key="k", ttl_seconds=420, deadline=time.monotonic() + 2.0))
    assert seen and seen[0] <= 2.0 - REPLAY_DEADLINE_MARGIN_SECONDS + 0.01


def test_settings_defaults_bounds_and_environment() -> None:
    settings = ReplayStoreSettings()
    assert (settings.timeout_seconds, settings.retries, settings.attempts, settings.appendfsync) == (5.0, 2, 3, "always")
    assert settings.budget_seconds == pytest.approx(3 * 5.0 + 2 * 2 * 0.2)
    loaded = ReplayStoreSettings.from_environment({
        "RAVEN_SERVICE_AUTH_REPLAY_TIMEOUT_SECONDS": "4",
        "RAVEN_SERVICE_AUTH_REPLAY_RETRIES": "1",
        "RAVEN_SERVICE_AUTH_REPLAY_APPENDFSYNC": "EverySec",
    })
    assert (loaded.timeout_seconds, loaded.retries, loaded.appendfsync) == (4.0, 1, "everysec")
    for bad in ({"timeout_seconds": 0.1}, {"timeout_seconds": 11}, {"retries": 6}, {"retries": True},
                {"retry_backoff_seconds": 3}, {"retry_after_seconds": 0}, {"appendfsync": "no"}):
        with pytest.raises(ServiceAuthConfigurationError):
            ReplayStoreSettings(**bad)
    with pytest.raises(ServiceAuthConfigurationError):
        ReplayStoreSettings.from_environment({"RAVEN_SERVICE_AUTH_REPLAY_RETRIES": "two"})


class _Config:
    def __init__(self, *, appendfsync: str, version: str = "7.4.11") -> None:
        self.appendfsync = appendfsync
        self.version = version

    async def ping(self):
        return True

    async def config_get(self, name: str):
        return {"appendonly": {"appendonly": "yes"}, "appendfsync": {"appendfsync": self.appendfsync},
                "maxmemory-policy": {"maxmemory-policy": "noeviction"}}[name]

    async def info(self, section: str):
        if section == "server":
            return {"redis_version": self.version}
        return {"aof_enabled": 1, "aof_last_write_status": "ok"}


@pytest.mark.parametrize(("configured", "running", "ok"), [
    ("everysec", "everysec", True), ("always", "always", True),
    ("everysec", "always", False), ("always", "everysec", False),
])
def test_startup_requires_the_store_to_run_exactly_the_configured_fsync_policy(configured, running, ok) -> None:
    store = RedisReplayStore(_Config(appendfsync=running), settings=ReplayStoreSettings(appendfsync=configured))
    if ok:
        asyncio.run(store.verify_durable_configuration())
    else:
        with pytest.raises(ServiceAuthConfigurationError, match="durable AOF"):
            asyncio.run(store.verify_durable_configuration())


def test_startup_refuses_a_redis_older_than_7_because_set_nx_get_needs_it() -> None:
    store = RedisReplayStore(_Config(appendfsync="always", version="6.2.14"))
    with pytest.raises(ServiceAuthConfigurationError, match="Redis >= 7"):
        asyncio.run(store.verify_durable_configuration())


def test_every_retry_recovery_and_outage_is_reported_without_the_key_or_the_token() -> None:
    events: list[tuple[str, dict]] = []

    async def no_sleep(_seconds):
        return None

    def observe(event, fields):
        events.append((event, fields))

    recovered = RedisReplayStore(_Redis(["lost-reply", "ok"]), settings=ReplayStoreSettings(), sleep=no_sleep,
                                 observer=observe)
    assert asyncio.run(recovered.consume(key="secret-nonce-key", ttl_seconds=420)) is True
    down = RedisReplayStore(_Redis(["timeout"] * 3), settings=ReplayStoreSettings(), sleep=no_sleep, observer=observe)
    with pytest.raises(ReplayStoreUnavailable):
        asyncio.run(down.consume(key="secret-nonce-key", ttl_seconds=420))

    transitions = [fields["transition"] for _event, fields in events]
    assert transitions == ["retry", "recovered_own_write", "retry", "retry", "unavailable"]
    assert {event for event, _ in events} == {"replay_store"}
    assert events[-1][1]["outcome"] == "failure" and events[-1][1]["attempts"] == 3
    assert "secret-nonce-key" not in repr(events)


def test_a_failing_observer_never_decides_the_authentication() -> None:
    def broken(_event, _fields):
        raise RuntimeError("log sink down")

    async def no_sleep(_seconds):
        return None

    store = RedisReplayStore(_Redis(["timeout", "ok"]), settings=ReplayStoreSettings(), sleep=no_sleep, observer=broken)
    assert asyncio.run(store.consume(key="k", ttl_seconds=420)) is True
