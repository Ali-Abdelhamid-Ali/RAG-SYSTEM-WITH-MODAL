"""Bearer-check state shared by every API process (capacity review 2026-11-09, B3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from scr.integrations.assistant_mobile.auth import BearerIdentityVerifier, BearerVerificationPolicy
from scr.integrations.assistant_mobile.failed_auth_limit import InProcessFailedAuthLimiter
from scr.integrations.assistant_mobile.shared_auth_state import (
    RedisFailedAuthLimiter,
    RedisNegativeVerdicts,
    RedisPrincipalVerdicts,
    SharedAuthStateSettings,
    bearer_auth_state,
)
from scr.integrations.frappe_rest.oauth import TokenIntrospection
from scr.shared.student_principal import StudentPrincipal


class FakeRedis:
    """``get``/``set(px=)``/``exists``/``pipeline`` over one dict; TTLs kept, not enforced."""

    def __init__(self, *, broken: bool = False) -> None:
        self.values: dict[str, bytes] = {}
        self.ttls: dict[str, int] = {}
        self.broken = broken

    def _check(self) -> None:
        if self.broken:
            raise ConnectionError("redis is down")

    def get(self, key):
        self._check()
        return self.values.get(key)

    def set(self, key, value, *, px):
        self._check()
        self.values[key] = value.encode() if isinstance(value, str) else value
        self.ttls[key] = px

    def exists(self, key):
        self._check()
        return int(key in self.values)

    def pipeline(self):
        self._check()
        redis, ops = self, []

        class Pipeline:
            def incr(self, key):
                ops.append(("incr", key))

            def expire(self, key, seconds):
                ops.append(("expire", key, seconds))

            def execute(self):
                for op in ops:
                    if op[0] == "incr":
                        redis.values[op[1]] = str(int(redis.values.get(op[1], b"0")) + 1).encode()
                    else:
                        redis.ttls[op[1]] = op[2] * 1000
        return Pipeline()


PRINCIPAL = StudentPrincipal(
    sub="student@example.invalid", role="student", channel="mobile", client_id="eye_college_mobile",
    expires_at=datetime(2026, 11, 9, 12, tzinfo=UTC),
)


def test_a_principal_round_trips_with_its_ttl_and_channels_never_mix() -> None:
    redis = FakeRedis()
    mobile, web = RedisPrincipalVerdicts(redis, channel="mobile"), RedisPrincipalVerdicts(redis, channel="web")
    mobile.put("h1", PRINCIPAL, ttl_seconds=12.5)
    assert mobile.get("h1") == PRINCIPAL and web.get("h1") is None
    [key] = redis.values
    assert "h1" in key and "student@" not in key and redis.ttls[key] == 12_500
    mobile.put("h2", PRINCIPAL, ttl_seconds=0)
    assert mobile.get("h2") is None


def test_a_refusal_is_shared_and_a_broken_redis_is_a_miss_never_an_error() -> None:
    redis = FakeRedis()
    negative = RedisNegativeVerdicts(redis, channel="mobile")
    negative.put("h1", True, ttl_seconds=30)
    assert negative.get("h1") is True and negative.get("h2") is None
    broken = FakeRedis(broken=True)
    assert RedisPrincipalVerdicts(broken, channel="mobile").get("h1") is None
    RedisPrincipalVerdicts(broken, channel="mobile").put("h1", PRINCIPAL, ttl_seconds=5)
    assert RedisNegativeVerdicts(broken, channel="mobile").get("h1") is None


def test_the_failed_check_budget_is_one_for_every_process_and_a_broken_redis_throttles_no_one() -> None:
    redis = FakeRedis()
    now = [1_800_000_000.0]
    first = RedisFailedAuthLimiter(redis, channel="mobile", per_minute=2, clock=lambda: now[0])
    second = RedisFailedAuthLimiter(redis, channel="mobile", per_minute=2, clock=lambda: now[0])
    first.record_failure("10.0.0.1")
    assert not second.throttled("10.0.0.1")
    second.record_failure("10.0.0.1")
    assert first.throttled("10.0.0.1") and second.throttled("10.0.0.1") and not first.throttled("10.0.0.2")
    now[0] += 60
    assert not first.throttled("10.0.0.1"), "a new minute is a new budget"
    broken = RedisFailedAuthLimiter(FakeRedis(broken=True), channel="mobile", per_minute=1)
    broken.record_failure("10.0.0.1")
    assert not broken.throttled("10.0.0.1")


def test_two_verifiers_on_one_redis_ask_frappe_once_per_token() -> None:
    class Authority:
        calls = 0

        def introspect_token(self, token):
            Authority.calls += 1
            return TokenIntrospection(
                active=True, client_id="eye_college_mobile", exp=int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
                email="student@example.invalid",
            )

        def get_logged_user(self, token):
            return "student@example.invalid"

    redis = FakeRedis()
    policy = BearerVerificationPolicy(
        allowed_client_ids=frozenset({"eye_college_mobile"}), cache_seconds=300, negative_cache_seconds=30,
        channel="mobile",
    )
    workers = []
    for _ in range(2):
        state = bearer_auth_state(SharedAuthStateSettings(store="redis"), channel="mobile", per_minute=20,
                                  redis_url="redis://unused", client_factory=lambda _url: redis)
        workers.append(BearerIdentityVerifier(Authority(), policy=policy, limiter=state.limiter,
                                              positive_cache=state.positive, negative_cache=state.negative))
    assert workers[0].verify("token-1", client_ip="10.0.0.1").sub == "student@example.invalid"
    assert workers[1].verify("token-1", client_ip="10.0.0.1").sub == "student@example.invalid"
    assert Authority.calls == 1


def test_the_state_settings_choose_memory_or_redis() -> None:
    assert SharedAuthStateSettings.from_environment({}).store == "memory"
    assert SharedAuthStateSettings.from_environment({"ASSISTANT_MOBILE_AUTH_STATE": "redis"}).store == "redis"
    with pytest.raises(RuntimeError, match="ASSISTANT_MOBILE_AUTH_STATE"):
        SharedAuthStateSettings.from_environment({"ASSISTANT_MOBILE_AUTH_STATE": "memcached"})
    memory = bearer_auth_state(SharedAuthStateSettings(), channel="mobile", per_minute=5, redis_url="")
    assert isinstance(memory.limiter, InProcessFailedAuthLimiter) and memory.positive is None
    with pytest.raises(RuntimeError, match="RAVEN_CHAT_REDIS_URL"):
        bearer_auth_state(SharedAuthStateSettings(store="redis"), channel="mobile", per_minute=5, redis_url="")
