from __future__ import annotations

import pytest

from scr.controllers.basecontroller import (
    BadRequest,
    Conflict,
    DependencyUnavailable,
    DomainError,
    Forbidden,
    NotFound,
)


@pytest.mark.parametrize(
    ("error_type", "status", "code"),
    [
        (DomainError, 400, "bad_request"),
        (BadRequest, 400, "bad_request"),
        (Forbidden, 403, "forbidden"),
        (NotFound, 404, "not_found"),
        (Conflict, 409, "conflict"),
        (DependencyUnavailable, 503, "dependency_unavailable"),
    ],
)
def test_domain_errors_expose_only_safe_status_and_default_code(error_type, status, code) -> None:
    error = error_type()
    assert error.status_code == status
    assert error.error_code == code
    assert error.message == code
    assert str(error) == code
