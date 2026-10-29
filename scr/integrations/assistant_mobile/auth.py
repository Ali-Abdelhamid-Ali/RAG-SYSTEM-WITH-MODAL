"""Bearer-token identity for the mobile API (WS3, decision P7).

The mobile app holds an OAuth access token issued by the university site to
the ``eye_college_mobile`` client (Frappe OAuth2 + PKCE).  The only identity
this API accepts is the user that token belongs to, asked of Frappe with
``GET /api/method/frappe.auth.get_logged_user`` (``FrappeRestClient.
get_logged_user``).  No body field names a student.

A positive answer is cached for ``ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS``
(default 60) under the SHA-256 of the token; the token itself is never
stored, logged or put in an error.  A refusal and an outage are never cached.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from hashlib import sha256
from typing import Protocol

from scr.integrations.frappe_rest.errors import FrappeAuthError, FrappeRestError, FrappeUnavailable
from scr.integrations.frappe_rest.identity import TtlCache
from scr.integrations.frappe_rest.parsing import FrappeValueError, required_name

__all__ = [
    "BearerIdentityVerifier",
    "LoggedUserReader",
    "MAX_TOKEN_LENGTH",
    "MobileAuthDenied",
    "MobileAuthUnavailable",
    "bearer_token",
]

MAX_TOKEN_LENGTH = 4_096
_CACHE_ENTRIES = 4_096


class MobileAuthDenied(RuntimeError):
    """No usable token, or Frappe refused it (401)."""


class MobileAuthUnavailable(RuntimeError):
    """Frappe could not be asked now (retry later)."""


class LoggedUserReader(Protocol):
    def get_logged_user(self, bearer_token: str) -> str: ...


def bearer_token(authorization: str | None) -> str:
    """The token of an ``Authorization: Bearer <token>`` header, or ``MobileAuthDenied``."""

    if not isinstance(authorization, str):
        raise MobileAuthDenied("no bearer token")
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if (
        scheme.lower() != "bearer"
        or not token
        or len(token) > MAX_TOKEN_LENGTH
        or any(ord(character) < 33 or ord(character) > 126 for character in token)
    ):
        raise MobileAuthDenied("malformed bearer token")
    return token


class BearerIdentityVerifier:
    """``verify(token) -> user``; sha256-keyed positive cache (see the module docstring)."""

    def __init__(
        self, reader: LoggedUserReader, *, cache_seconds: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._reader = reader
        self._cache: TtlCache[str, str] = TtlCache(ttl_seconds=cache_seconds, max_entries=_CACHE_ENTRIES, clock=clock)

    def verify(self, token: str) -> str:
        key = sha256(token.encode("utf-8")).hexdigest()
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            user = required_name(self._reader.get_logged_user(token))
        except FrappeAuthError:
            raise MobileAuthDenied("the bearer token was refused") from None
        except FrappeUnavailable:
            raise MobileAuthUnavailable("the identity source is unavailable") from None
        except (FrappeRestError, FrappeValueError, ValueError, TypeError):
            # Any other answer (403, 404, a malformed body) proves no identity.
            raise MobileAuthDenied("the bearer token names no user") from None
        self._cache.put(key, user)
        return user
