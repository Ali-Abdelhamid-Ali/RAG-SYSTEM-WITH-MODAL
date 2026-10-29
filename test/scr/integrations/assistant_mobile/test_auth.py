"""Bearer identity: header parsing, the sha256-keyed cache, refusals (WS3)."""

from __future__ import annotations

from hashlib import sha256

import pytest

from scr.integrations.assistant_mobile.auth import (
    BearerIdentityVerifier,
    MobileAuthDenied,
    MobileAuthUnavailable,
    bearer_token,
)
from scr.integrations.frappe_rest.errors import FrappeAuthError, FrappeNotFound, FrappeUnavailable

TOKEN = "tok_0123456789abcdef"
USER = "student@example.invalid"


class Reader:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[str] = []

    def get_logged_user(self, bearer_token: str) -> str:
        self.calls.append(bearer_token)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.mark.parametrize("header", [f"Bearer {TOKEN}", f"bearer {TOKEN}", f"  Bearer   {TOKEN} "])
def test_the_token_is_read_from_a_bearer_header(header) -> None:
    assert bearer_token(header) == TOKEN


@pytest.mark.parametrize("header", [None, "", "Bearer", "Bearer ", f"Basic {TOKEN}", "Bearer a b", "Bearer " + "x" * 4097,
                                    "Bearer tök"])
def test_a_missing_or_malformed_header_is_denied(header) -> None:
    with pytest.raises(MobileAuthDenied):
        bearer_token(header)


def test_a_valid_token_is_checked_once_then_cached_for_the_window() -> None:
    reader, clock = Reader(USER, USER), Clock()
    verifier = BearerIdentityVerifier(reader, cache_seconds=60, clock=clock)
    assert verifier.verify(TOKEN) == USER
    clock.now += 59
    assert verifier.verify(TOKEN) == USER
    assert reader.calls == [TOKEN]
    clock.now += 2
    assert verifier.verify(TOKEN) == USER
    assert reader.calls == [TOKEN, TOKEN]


def test_the_cache_is_keyed_by_the_tokens_hash_and_never_holds_the_token() -> None:
    verifier = BearerIdentityVerifier(Reader(USER), cache_seconds=60)
    verifier.verify(TOKEN)
    stored = verifier._cache._entries
    assert list(stored) == [sha256(TOKEN.encode()).hexdigest()]
    assert TOKEN not in repr(stored)


def test_a_refused_token_is_401_and_never_cached() -> None:
    reader = Reader(FrappeAuthError("no", status=401), USER)
    verifier = BearerIdentityVerifier(reader, cache_seconds=60)
    with pytest.raises(MobileAuthDenied) as refused:
        verifier.verify(TOKEN)
    assert TOKEN not in str(refused.value)
    assert verifier.verify(TOKEN) == USER
    assert len(reader.calls) == 2


@pytest.mark.parametrize("answer", [FrappeNotFound("x", status=404), " padded", ""])
def test_any_other_answer_proves_no_identity(answer) -> None:
    with pytest.raises(MobileAuthDenied):
        BearerIdentityVerifier(Reader(answer), cache_seconds=60).verify(TOKEN)


def test_an_outage_is_retryable_and_never_cached() -> None:
    reader = Reader(FrappeUnavailable("down"), USER)
    verifier = BearerIdentityVerifier(reader, cache_seconds=60)
    with pytest.raises(MobileAuthUnavailable):
        verifier.verify(TOKEN)
    assert verifier.verify(TOKEN) == USER


def test_a_zero_window_disables_the_cache() -> None:
    reader = Reader(USER, USER)
    verifier = BearerIdentityVerifier(reader, cache_seconds=0)
    verifier.verify(TOKEN)
    verifier.verify(TOKEN)
    assert len(reader.calls) == 2
