"""Bearer-token identity for the mobile API and the chat routes (WS3, decision P7; ``raven``).

The mobile app holds an OAuth access token issued by the university site to
the ``eye_college_mobile`` client (Frappe OAuth2 + PKCE).  The only identity
this API accepts is the user that token belongs to.  No body field names a
student.

**The check of a token not in the cache (hardened 2026-11-02), in order:**

1. the client address is not over its failed-check budget
   (``FailedAuthLimiter``), else ``MobileAuthThrottled`` (HTTP 429);
2. the token was not refused in the last ``negative_cache_seconds``
   (negative cache), else ``MobileAuthDenied`` with no call to Frappe;
3. ``introspect_token``: ``active`` is ``True``, ``client_id`` is one of
   ``allowed_client_ids`` and ``exp`` is later than now -- checked here,
   because Frappe's ``active`` only means "not revoked";
4. ``get_logged_user`` with the token (Frappe checks expiry, revocation and
   that the user is enabled) names the user; when the introspection carried
   an ``email`` it must equal that user (case-insensitive).

Any mismatch is ``MobileAuthDenied`` (and counts against the address); an
outage (``FrappeUnavailable``, a rate-limited or malformed Frappe answer) is
``MobileAuthUnavailable`` and is never cached.

**Caches**, both keyed by the token's SHA-256, bounded and thread-safe: a
positive answer lives ``min(exp - now, cache_seconds)``; a refusal lives
``negative_cache_seconds``.  They live in this process unless the
composition root passes shared ones (``shared_auth_state``, capacity review
2026-11-09, B3), so every API worker sees one verdict.  The token itself is never stored, logged or put
in an error; log lines carry only a fixed reason code.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from threading import Lock
from typing import Generic, NoReturn, Protocol, TypeVar

from scr.integrations.assistant_mobile.failed_auth_limit import FailedAuthLimiter
from scr.integrations.frappe_rest.errors import (
    FrappeProtocolError,
    FrappeRateLimited,
    FrappeRestError,
    FrappeUnavailable,
)
from scr.integrations.frappe_rest.oauth import TokenIntrospection
from scr.integrations.frappe_rest.parsing import FrappeValueError, required_name
from scr.shared.bearer_token import MAX_BEARER_TOKEN_LENGTH, BearerTokenMalformed
from scr.shared.bearer_token import bearer_token as _parse_bearer_token
from scr.shared.student_principal import PRINCIPAL_CHANNELS, PrincipalChannel, StudentPrincipal

__all__ = [
    "BearerIdentityVerifier",
    "BearerVerificationPolicy",
    "MAX_TOKEN_LENGTH",
    "DENIAL_REASONS",
    "MobileAuthDenied",
    "MobileAuthThrottled",
    "MobileAuthUnavailable",
    "TokenAuthority",
    "VerdictCache",
    "bearer_token",
]

MAX_TOKEN_LENGTH = MAX_BEARER_TOKEN_LENGTH
_CACHE_ENTRIES = 4_096
LOGGER = logging.getLogger("rag.assistant.mobile")

_V = TypeVar("_V")


#: The check's refusal reasons as the ``mobile_refusal`` line names them
#: (plan 2026-11-10, phase 1): fixed code labels, never the token or an e-mail.
DENIAL_REASONS = {
    "malformed": "token_malformed",
    "negative_cache": "token_recently_refused",
    "inactive": "token_inactive",
    "client_id": "client_not_allowed",
    "expired": "token_expired",
    "email_mismatch": "email_mismatch",
    "introspect_refused": "introspect_refused",
    "logged_user_refused": "logged_user_refused",
}


class MobileAuthDenied(RuntimeError):
    """No usable token, or the token failed a check (401); ``reason`` is a ``DENIAL_REASONS`` value."""

    def __init__(self, message: str, *, reason: str = "token_refused") -> None:
        super().__init__(message)
        self.reason = reason


class MobileAuthUnavailable(RuntimeError):
    """Frappe could not be asked now (retry later, 503)."""


class MobileAuthThrottled(RuntimeError):
    """The client address used its failed-check budget for this minute (429)."""


class TokenAuthority(Protocol):
    """The two Frappe calls of the check (``FrappeRestClient`` implements both)."""

    def introspect_token(self, token: str) -> TokenIntrospection: ...

    def get_logged_user(self, bearer_token: str) -> str: ...


@dataclass(frozen=True, slots=True)
class BearerVerificationPolicy:
    """The check's bounds, built once by the composition root from typed settings."""

    allowed_client_ids: frozenset[str]
    cache_seconds: int
    negative_cache_seconds: int
    channel: PrincipalChannel = "mobile"

    def __post_init__(self) -> None:
        if not self.allowed_client_ids or not all(isinstance(item, str) and item for item in self.allowed_client_ids):
            raise ValueError("allowed_client_ids must name at least one client")
        for name in ("cache_seconds", "negative_cache_seconds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_POSITIVE_CACHE_SECONDS:
                raise ValueError(f"{name} must be an integer between 0 and 3600")
        if self.channel not in PRINCIPAL_CHANNELS:
            raise ValueError("channel is invalid")


def bearer_token(authorization: str | None) -> str:
    """The token of an ``Authorization: Bearer <token>`` header, or ``MobileAuthDenied``.

    The shape rule is the platform's one parser (``scr/shared/bearer_token.py``).
    """

    try:
        return _parse_bearer_token(authorization)
    except BearerTokenMalformed as error:
        raise MobileAuthDenied(str(error), reason=DENIAL_REASONS["malformed"]) from None


class _DeadlineCache(Generic[_V]):
    """Bounded LRU whose entries each carry their own monotonic deadline (thread-safe)."""

    def __init__(self, *, max_entries: int, clock: Callable[[], float]) -> None:
        self._max = max(int(max_entries), 1)
        self._clock = clock
        self._lock = Lock()
        self._entries: OrderedDict[str, tuple[float, _V]] = OrderedDict()

    def get(self, key: str) -> _V | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry[0] <= self._clock():
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return entry[1]

    def put(self, key: str, value: _V, *, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            return
        with self._lock:
            self._entries[key] = (self._clock() + ttl_seconds, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)


class VerdictCache(Protocol[_V]):
    """A TTL cache of verdicts by token hash (in process, or shared: ``shared_auth_state``)."""

    def get(self, key: str) -> _V | None: ...

    def put(self, key: str, value: _V, *, ttl_seconds: float) -> None: ...


from scr.shared.mobile_cache_policy import MAX_POSITIVE_CACHE_SECONDS


class BearerIdentityVerifier:
    """``verify(token, client_ip=...) -> StudentPrincipal`` (see the module docstring)."""

    def __init__(
        self,
        authority: TokenAuthority,
        *,
        policy: BearerVerificationPolicy,
        limiter: FailedAuthLimiter,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        positive_cache: VerdictCache[StudentPrincipal] | None = None,
        negative_cache: VerdictCache[bool] | None = None,
        identity_epoch_resolver: Callable[[str], str] | None = None,
        positive_cache_guard=None,
    ) -> None:
        self._authority = authority
        self._positive_cache_guard = positive_cache_guard
        self._identity_epoch_resolver = identity_epoch_resolver
        self._policy = policy
        self._limiter = limiter
        self._wall_clock = wall_clock
        self._positive: VerdictCache[StudentPrincipal] = (
            positive_cache if positive_cache is not None else _DeadlineCache(max_entries=_CACHE_ENTRIES, clock=clock)
        )
        self._negative: VerdictCache[bool] = (
            negative_cache if negative_cache is not None else _DeadlineCache(max_entries=_CACHE_ENTRIES, clock=clock)
        )

    def verify(self, token: str, *, client_ip: str, require_epoch: bool = False) -> StudentPrincipal:
        key = sha256(token.encode("utf-8")).hexdigest()
        cached = self._positive.get(key)
        if cached is not None and (not require_epoch or cached.identity_epoch is not None):
            return cached
        if self._limiter.throttled(client_ip):
            LOGGER.warning("mobile_auth_refused reason=throttled")
            raise MobileAuthThrottled("too many failed bearer checks")
        if self._negative.get(key):
            self._deny(key, client_ip, "negative_cache", remember=False)
        try:
            principal, lifetime = self._check(token, require_epoch=require_epoch)
        except _Refused as refused:
            self._deny(key, client_ip, refused.reason, remember=True)
        ttl = min(lifetime, float(self._policy.cache_seconds))
        if self._positive_cache_guard is None:
            self._positive.put(key, principal, ttl_seconds=ttl)
        else:
            try:
                token = self._positive_cache_guard(principal.sub, principal.identity_epoch)
            except Exception as error:
                raise MobileAuthUnavailable("identity admission unavailable") from error
            if token is None:
                raise MobileAuthUnavailable("identity retirement is active")
            try:
                self._positive.put(key, principal, ttl_seconds=ttl)
            finally:
                token.close()
        return principal

    def _deny(self, key: str, client_ip: str, reason: str, *, remember: bool) -> NoReturn:
        if remember:
            self._negative.put(key, True, ttl_seconds=float(self._policy.negative_cache_seconds))
        self._limiter.record_failure(client_ip)
        LOGGER.info("mobile_auth_refused reason=%s", reason)
        raise MobileAuthDenied("the bearer token was refused", reason=DENIAL_REASONS.get(reason, "token_refused"))

    def _check(self, token: str, *, require_epoch: bool = False) -> tuple[StudentPrincipal, float]:
        """The principal and how long (seconds) the token stays valid; ``_Refused`` or ``MobileAuthUnavailable``."""

        with _frappe_errors("introspect"):
            facts = self._authority.introspect_token(token)
        now = self._wall_clock()
        if facts.active is not True:
            raise _Refused("inactive")
        if facts.client_id is None or facts.client_id not in self._policy.allowed_client_ids:
            raise _Refused("client_id")
        if facts.exp is None or facts.exp <= now:
            raise _Refused("expired")
        with _frappe_errors("logged_user"):
            user = required_name(self._authority.get_logged_user(token))
        if facts.email is not None and facts.email.casefold() != user.casefold():
            raise _Refused("email_mismatch")
        initial_exp = facts.exp
        epoch = None
        if require_epoch:
            if self._identity_epoch_resolver is None:
                raise MobileAuthUnavailable("identity epoch unavailable")
            try:
                epoch = self._identity_epoch_resolver(user)
            except Exception as error:
                raise MobileAuthUnavailable("identity epoch unavailable") from error
            if not isinstance(epoch, str) or len(epoch) != 64 or any(c not in "0123456789abcdef" for c in epoch):
                raise MobileAuthUnavailable("identity epoch unavailable")
            with _frappe_errors("introspect"):
                again = self._authority.introspect_token(token)
            checked_at = self._wall_clock()
            if again.active is not True:
                raise _Refused("inactive")
            if again.client_id != facts.client_id or again.client_id not in self._policy.allowed_client_ids:
                raise _Refused("client_id")
            if again.exp is None or min(initial_exp, again.exp) <= checked_at:
                raise _Refused("expired")
            if again.email is not None and again.email.casefold() != user.casefold():
                raise _Refused("email_mismatch")
            facts = again
            now = checked_at
        principal = StudentPrincipal(
            sub=user,
            role="student",
            channel=self._policy.channel,
            client_id=facts.client_id,
            expires_at=datetime.fromtimestamp(facts.exp, UTC), identity_epoch=epoch,
        )
        return principal, min(initial_exp, facts.exp) - now


class _Refused(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _frappe_errors:
    """Frappe's errors as the check's: an outage is ``MobileAuthUnavailable``, a refusal ``_Refused``."""

    def __init__(self, step: str) -> None:
        self._step = step

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None, _traceback: object) -> bool:
        if error is None:
            return False
        if isinstance(error, (FrappeUnavailable, FrappeRateLimited, FrappeProtocolError)):
            raise MobileAuthUnavailable("the identity source is unavailable") from None
        if isinstance(error, (FrappeRestError, FrappeValueError, ValueError, TypeError)):
            # 401/403/404/417 or a malformed user: proves no identity.
            raise _Refused(f"{self._step}_refused") from None
        return False
