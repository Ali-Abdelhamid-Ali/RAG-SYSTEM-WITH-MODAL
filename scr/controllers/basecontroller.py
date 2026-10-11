"""Framework-independent domain errors mapped to HTTP at application level.

``scr.main`` maps every ``DomainError`` to the canonical
``{error, detail, request_id}`` envelope.  The library routes, the library API
service and the access layer raise these.  The legacy RAG controllers that
gave this module its name (and their ``BaseController`` guard helpers) were
retired on 2026-10-06; only the error types remain, and they are live.
"""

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


class NotFound(DomainError):
    status_code = 404
    error_code = "not_found"


class Conflict(DomainError):
    status_code = 409
    error_code = "conflict"


class DependencyUnavailable(DomainError):
    status_code = 503
    error_code = "dependency_unavailable"
