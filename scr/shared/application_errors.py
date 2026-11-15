"""Framework-independent application error contracts."""

from __future__ import annotations


class DomainError(Exception):
    """A safe error that can be mapped to an HTTP response at app level."""

    status_code = 400
    error_code = "bad_request"

    def __init__(self, message: str | None = None) -> None:
        self.message = message or self.error_code
        super().__init__(self.message)


class BadRequest(DomainError):
    status_code = 400
    error_code = "bad_request"


class Forbidden(DomainError):
    status_code = 403
    error_code = "forbidden"


class DependencyUnavailable(DomainError):
    status_code = 503
    error_code = "dependency_unavailable"
