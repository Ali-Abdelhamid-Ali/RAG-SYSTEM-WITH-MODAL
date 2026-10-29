"""Typed errors of the Frappe REST client.

Every message is fixed text.  No response body, credential, URL query, user
id or student text ever enters a message or an attribute.  The only value
taken from a response is Frappe's ``exc_type`` (an exception class name),
and only when it is a plain bounded identifier.
"""

from __future__ import annotations

import re

__all__ = [
    "FrappeAuthError",
    "FrappeNotFound",
    "FrappePermissionDenied",
    "FrappeProtocolError",
    "FrappeRateLimited",
    "FrappeRequestRejected",
    "FrappeRestError",
    "FrappeUnavailable",
    "safe_exc_type",
]

_EXC_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]{0,79}$")


def safe_exc_type(value: object) -> str | None:
    """Frappe's ``exc_type`` when it is a plain identifier, else ``None``."""

    return value if isinstance(value, str) and _EXC_TYPE.fullmatch(value) else None


class FrappeRestError(RuntimeError):
    """Base error; ``status`` is the HTTP status when one was received."""

    def __init__(self, message: str, *, status: int | None = None, exc_type: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.exc_type = safe_exc_type(exc_type)


class FrappeAuthError(FrappeRestError):
    """401: the credential was refused (wrong, revoked or expired)."""


class FrappePermissionDenied(FrappeRestError):
    """403: the principal may not read or write this document."""


class FrappeNotFound(FrappeRestError):
    """404: the document (or method) does not exist for this principal."""


class FrappeRequestRejected(FrappeRestError):
    """Any other 4xx (417 validation, 409, 400 ...): retrying cannot help."""


class FrappeProtocolError(FrappeRestError):
    """A 2xx whose body is not the documented Frappe shape."""


class FrappeUnavailable(FrappeRestError):
    """Transient: transport failure, timeout, 5xx, or the circuit is open."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        exc_type: str | None = None,
        retry_after_seconds: int = 1,
    ) -> None:
        super().__init__(message, status=status, exc_type=exc_type)
        self.retry_after_seconds = min(max(int(retry_after_seconds), 1), 60)


class FrappeRateLimited(FrappeUnavailable):
    """429: transient, but never retried inside the client."""
