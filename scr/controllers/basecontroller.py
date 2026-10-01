"""Framework-independent controller primitives.

The parent FastAPI application owns authentication and persistence.  Controllers
only receive already-verified context and explicit ports, which keeps this RAG
module mountable in another application and straightforward to unit test.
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


class BaseController:
    """Common validation used by domain controllers; contains no HTTP parsing."""

    @staticmethod
    def require_admin(is_admin: bool) -> None:
        if not is_admin:
            raise Forbidden("This operation requires an administrator role")

    @staticmethod
    def require_nonempty(value: str, field_name: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise BadRequest(f"{field_name} is required")
        return normalized
