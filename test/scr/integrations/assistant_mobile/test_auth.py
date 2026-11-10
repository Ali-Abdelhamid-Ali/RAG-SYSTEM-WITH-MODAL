"""Bearer identity: introspection + get_logged_user, both caches, the failed-check budget (2026-11-02)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from hashlib import sha256

import pytest

from scr.integrations.assistant_mobile.auth import (
    BearerIdentityVerifier,
    BearerVerificationPolicy,
    MobileAuthDenied,
    MobileAuthThrottled,
    MobileAuthUnavailable,
    bearer_token,
)
from scr.integrations.assistant_mobile.failed_auth_limit import InProcessFailedAuthLimiter
from scr.integrations.frappe_rest.errors import (
    FrappeAuthError,
    FrappeNotFound,
    FrappeProtocolError,
    FrappeRateLimited,
    FrappeUnavailable,
)
from scr.integrations.frappe_rest.oauth import TokenIntrospection
from scr.shared.student_principal import StudentPrincipal

TOKEN = "tok_0123456789abcdef_SECRET"
USER = "student@example.invalid"
CLIENT = "eye_college_mobile"
IP = "203.0.113.7"
NOW = 1_800_000_000.0


def _facts(**overrides) -> TokenIntrospection:
    fields = {"active": True, "client_id": CLIENT, "exp": int(NOW) + 3600, "scope": "all openid", "email": USER}
    fields.update(overrides)
    return TokenIntrospection(**fields)


class Authority:
    """Fake Frappe: queued answers for each call; records only the call names."""

    def __init__(self, *, introspections=(), users=()) -> None:
        self.introspections = list(introspections)
        self.users = list(users)
        self.calls: list[str] = []

    def introspect_token(self, token: str) -> TokenIntrospection:
        self.calls.append("introspect")
        answer = self.introspections.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def get_logged_user(self, bearer_token: str) -> str:
        self.calls.append("logged_user")
        answer = self.users.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _verifier(authority, *, cache=300, negative=30, per_minute=20, mono=None, wall=None, clients=(CLIENT,)):
    mono = mono or Clock(1000.0)
    wall = wall or Clock(NOW)
    policy = BearerVerificationPolicy(
        allowed_client_ids=frozenset(clients), cache_seconds=cache, negative_cache_seconds=negative
    )
    limiter = InProcessFailedAuthLimiter(per_minute=per_minute, clock=mono)
    return BearerIdentityVerifier(authority, policy=policy, limiter=limiter, clock=mono, wall_clock=wall)


def _ok(n: int = 1) -> Authority:
    return Authority(introspections=[_facts() for _ in range(n)], users=[USER] * n)


@pytest.mark.parametrize("header", [f"Bearer {TOKEN}", f"bearer {TOKEN}", f"  Bearer   {TOKEN} "])
def test_the_token_is_read_from_a_bearer_header(header) -> None:
    assert bearer_token(header) == TOKEN


@pytest.mark.parametrize("header", [None, "", "Bearer", "Bearer ", f"Basic {TOKEN}", "Bearer a b", "Bearer " + "x" * 4097,
                                    "Bearer tök"])
def test_a_missing_or_malformed_header_is_denied(header) -> None:
    with pytest.raises(MobileAuthDenied):
        bearer_token(header)


def test_a_valid_token_is_introspected_then_named_and_returns_the_principal() -> None:
    authority = _ok()
    principal = _verifier(authority).verify(TOKEN, client_ip=IP)
    assert authority.calls == ["introspect", "logged_user"]
    assert principal == StudentPrincipal(
        sub=USER, role="student", channel="mobile", client_id=CLIENT,
        expires_at=datetime.fromtimestamp(int(NOW) + 3600, UTC),
    )


def test_an_introspection_without_email_still_needs_get_logged_user() -> None:
    authority = Authority(introspections=[_facts(email=None)], users=[USER])
    assert _verifier(authority).verify(TOKEN, client_ip=IP).sub == USER
    assert authority.calls == ["introspect", "logged_user"]


def test_the_email_match_is_case_insensitive() -> None:
    authority = Authority(introspections=[_facts(email="Student@Example.INVALID")], users=[USER])
    assert _verifier(authority).verify(TOKEN, client_ip=IP).sub == USER


@pytest.mark.parametrize(("facts", "user_calls"), [
    (_facts(exp=int(NOW)), 0),           # expired: exp == now
    (_facts(exp=int(NOW) - 60), 0),      # expired
    (_facts(exp=None), 0),               # no expiry at all
    (_facts(active=False), 0),           # revoked or unknown
    (_facts(client_id="other_app"), 0),  # another OAuth client
    (_facts(client_id=None), 0),
    (_facts(email="someone.else@example.invalid"), 1),  # email mismatch
])
def test_every_mismatch_is_denied(facts, user_calls) -> None:
    authority = Authority(introspections=[facts], users=[USER])
    with pytest.raises(MobileAuthDenied):
        _verifier(authority).verify(TOKEN, client_ip=IP)
    assert authority.calls.count("logged_user") == user_calls


@pytest.mark.parametrize("answer", [FrappeAuthError("no", status=401), FrappeNotFound("x", status=404), " padded", ""])
def test_a_refusal_of_get_logged_user_is_denied(answer) -> None:
    authority = Authority(introspections=[_facts()], users=[answer])
    with pytest.raises(MobileAuthDenied):
        _verifier(authority).verify(TOKEN, client_ip=IP)


def test_a_refused_introspection_is_denied() -> None:
    authority = Authority(introspections=[FrappeAuthError("no", status=401)])
    with pytest.raises(MobileAuthDenied):
        _verifier(authority).verify(TOKEN, client_ip=IP)


@pytest.mark.parametrize("outage", [
    FrappeUnavailable("down"), FrappeRateLimited("slow", status=429), FrappeProtocolError("bad body"),
])
@pytest.mark.parametrize("step", ["introspect", "logged_user"])
def test_an_outage_is_retryable_and_never_cached(outage, step) -> None:
    if step == "introspect":
        authority = Authority(introspections=[outage, _facts()], users=[USER])
    else:
        authority = Authority(introspections=[_facts(), _facts()], users=[outage, USER])
    verifier = _verifier(authority, per_minute=1)
    with pytest.raises(MobileAuthUnavailable):
        verifier.verify(TOKEN, client_ip=IP)
    # Not negative-cached and not counted against the address.
    assert verifier.verify(TOKEN, client_ip=IP).sub == USER


def test_a_positive_answer_is_cached_by_the_tokens_hash_for_the_window() -> None:
    mono = Clock(1000.0)
    authority = _ok(2)
    verifier = _verifier(authority, cache=300, mono=mono)
    verifier.verify(TOKEN, client_ip=IP)
    mono.now += 299
    verifier.verify(TOKEN, client_ip=IP)
    assert authority.calls == ["introspect", "logged_user"]
    assert list(verifier._positive._entries) == [sha256(TOKEN.encode()).hexdigest()]
    assert TOKEN not in repr(verifier._positive._entries)
    mono.now += 2
    verifier.verify(TOKEN, client_ip=IP)
    assert authority.calls.count("introspect") == 2


def test_the_positive_cache_never_outlives_the_tokens_exp() -> None:
    mono = Clock(1000.0)
    authority = Authority(introspections=[_facts(exp=int(NOW) + 40)] * 2, users=[USER, USER])
    verifier = _verifier(authority, cache=300, mono=mono)
    verifier.verify(TOKEN, client_ip=IP)
    mono.now += 39
    verifier.verify(TOKEN, client_ip=IP)
    assert authority.calls.count("introspect") == 1
    mono.now += 2  # past exp, though well inside the 300 s window
    verifier.verify(TOKEN, client_ip=IP)
    assert authority.calls.count("introspect") == 2


def test_a_zero_window_disables_the_positive_cache() -> None:
    authority = _ok(2)
    verifier = _verifier(authority, cache=0)
    verifier.verify(TOKEN, client_ip=IP)
    verifier.verify(TOKEN, client_ip=IP)
    assert authority.calls.count("introspect") == 2


def test_a_negative_cache_hit_makes_zero_frappe_calls() -> None:
    mono = Clock(1000.0)
    authority = Authority(introspections=[_facts(active=False), _facts()], users=[USER])
    verifier = _verifier(authority, negative=30, mono=mono)
    with pytest.raises(MobileAuthDenied):
        verifier.verify(TOKEN, client_ip=IP)
    calls = list(authority.calls)
    mono.now += 29
    with pytest.raises(MobileAuthDenied):
        verifier.verify(TOKEN, client_ip=IP)
    assert authority.calls == calls
    mono.now += 2
    assert verifier.verify(TOKEN, client_ip=IP).sub == USER


def test_too_many_failures_from_one_address_is_throttled_without_asking_frappe() -> None:
    mono = Clock(1200.0)  # the start of a minute window
    authority = Authority(introspections=[_facts(active=False)] * 3)
    verifier = _verifier(authority, per_minute=3, negative=0, mono=mono)
    for _ in range(3):
        with pytest.raises(MobileAuthDenied):
            verifier.verify(TOKEN, client_ip=IP)
    calls = len(authority.calls)
    with pytest.raises(MobileAuthThrottled):
        verifier.verify("another_token_value", client_ip=IP)
    assert len(authority.calls) == calls
    # Another address is not affected, and the next minute starts afresh.
    authority.introspections.append(_facts())
    authority.users.append(USER)
    assert verifier.verify("another_token_value", client_ip="198.51.100.1").sub == USER
    mono.now += 60
    authority.introspections.append(_facts())
    authority.users.append(USER)
    assert verifier.verify("third_token_value", client_ip=IP).sub == USER


def test_negative_cache_hits_count_against_the_address() -> None:
    authority = Authority(introspections=[_facts(active=False)])
    verifier = _verifier(authority, per_minute=2, mono=Clock(1200.0))
    for _ in range(2):
        with pytest.raises(MobileAuthDenied):
            verifier.verify(TOKEN, client_ip=IP)
    with pytest.raises(MobileAuthThrottled):
        verifier.verify(TOKEN, client_ip=IP)


def test_a_cached_valid_token_is_served_even_from_a_throttled_address() -> None:
    authority = Authority(introspections=[_facts(), _facts(active=False)], users=[USER])
    verifier = _verifier(authority, per_minute=1, mono=Clock(1200.0))
    verifier.verify(TOKEN, client_ip=IP)
    with pytest.raises(MobileAuthDenied):
        verifier.verify("bad_token_value", client_ip=IP)
    assert verifier.verify(TOKEN, client_ip=IP).sub == USER


@pytest.mark.parametrize("kwargs", [
    {"allowed_client_ids": frozenset(), "cache_seconds": 1, "negative_cache_seconds": 1},
    {"allowed_client_ids": frozenset({CLIENT}), "cache_seconds": 3601, "negative_cache_seconds": 1},
    {"allowed_client_ids": frozenset({CLIENT}), "cache_seconds": 1, "negative_cache_seconds": -1},
    {"allowed_client_ids": frozenset({CLIENT}), "cache_seconds": 1, "negative_cache_seconds": 1, "channel": "sms"},
])
def test_the_policy_refuses_bad_bounds(kwargs) -> None:
    with pytest.raises(ValueError):
        BearerVerificationPolicy(**kwargs)


def test_the_token_never_appears_in_logs_or_errors(caplog) -> None:
    caplog.set_level(logging.DEBUG)
    texts: list[str] = []
    scenarios = [
        Authority(introspections=[_facts(active=False)]),
        Authority(introspections=[_facts(email="x@example.invalid")], users=[USER]),
        Authority(introspections=[FrappeUnavailable("down")]),
        Authority(introspections=[_facts()], users=[FrappeAuthError("no", status=401)]),
    ]
    for authority in scenarios:
        with pytest.raises((MobileAuthDenied, MobileAuthUnavailable, MobileAuthThrottled)) as raised:
            _verifier(authority, per_minute=1).verify(TOKEN, client_ip=IP)
        error = raised.value
        texts += [str(error), repr(error), repr(error.__cause__), repr(error.__context__)]
    throttled = _verifier(Authority(introspections=[_facts(active=False)]), per_minute=1)
    with pytest.raises(MobileAuthDenied):
        throttled.verify(TOKEN, client_ip=IP)
    with pytest.raises(MobileAuthThrottled) as raised:
        throttled.verify(TOKEN, client_ip=IP)
    texts.append(str(raised.value))
    texts += [record.getMessage() for record in caplog.records]
    assert any("mobile_auth_refused" in text for text in texts)
    assert not [text for text in texts if TOKEN in text or sha256(TOKEN.encode()).hexdigest() in text]


# -- plan 2026-11-10 (phase 1): each denial carries a fixed reason for the refusal line --


@pytest.mark.parametrize(("authority", "reason"), [
    (Authority(introspections=[_facts(active=False)]), "token_inactive"),
    (Authority(introspections=[_facts(client_id="other_app")]), "client_not_allowed"),
    (Authority(introspections=[_facts(exp=int(NOW) - 60)]), "token_expired"),
    (Authority(introspections=[_facts(email="someone.else@example.invalid")], users=[USER]), "email_mismatch"),
    (Authority(introspections=[FrappeAuthError("no", status=401)]), "introspect_refused"),
    (Authority(introspections=[_facts()], users=[FrappeAuthError("no", status=401)]), "logged_user_refused"),
])
def test_each_denial_names_its_fixed_reason(authority, reason) -> None:
    with pytest.raises(MobileAuthDenied) as denied:
        _verifier(authority).verify(TOKEN, client_ip=IP)
    assert denied.value.reason == reason
    assert TOKEN not in str(denied.value) and USER not in str(denied.value)


def test_a_repeated_refused_token_and_a_malformed_header_name_their_reasons() -> None:
    verifier = _verifier(Authority(introspections=[_facts(active=False)]))
    with pytest.raises(MobileAuthDenied):
        verifier.verify(TOKEN, client_ip=IP)
    with pytest.raises(MobileAuthDenied) as again:
        verifier.verify(TOKEN, client_ip=IP)
    assert again.value.reason == "token_recently_refused"
    with pytest.raises(MobileAuthDenied) as malformed:
        bearer_token("Basic abc")
    assert malformed.value.reason == "token_malformed"
