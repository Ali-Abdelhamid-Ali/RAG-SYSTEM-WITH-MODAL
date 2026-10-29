"""The typed error taxonomy carries only fixed text, a status and a safe ``exc_type``."""

from __future__ import annotations

from scr.integrations.frappe_rest.errors import (
    FrappeAuthError,
    FrappeNotFound,
    FrappePermissionDenied,
    FrappeRateLimited,
    FrappeRequestRejected,
    FrappeRestError,
    FrappeUnavailable,
    safe_exc_type,
)


def test_every_error_is_a_frappe_rest_error() -> None:
    for kind in (FrappeAuthError, FrappeNotFound, FrappePermissionDenied, FrappeRequestRejected, FrappeUnavailable):
        assert issubclass(kind, FrappeRestError)
    assert issubclass(FrappeRateLimited, FrappeUnavailable)


def test_only_a_plain_identifier_survives_as_exc_type() -> None:
    assert safe_exc_type("frappe.exceptions.PermissionError") == "frappe.exceptions.PermissionError"
    for unsafe in ("<script>", "a b", "x" * 81, 7, None, "student@example.invalid"):
        assert safe_exc_type(unsafe) is None
    assert FrappeAuthError("refused", status=401, exc_type="a b").exc_type is None


def test_retry_after_is_bounded() -> None:
    assert FrappeUnavailable("x", retry_after_seconds=0).retry_after_seconds == 1
    assert FrappeUnavailable("x", retry_after_seconds=3600).retry_after_seconds == 60
