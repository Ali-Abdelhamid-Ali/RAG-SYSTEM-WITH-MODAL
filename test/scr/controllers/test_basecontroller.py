from __future__ import annotations

import pytest

from scr.controllers.basecontroller import (
    BadRequest,
    BaseController,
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


def test_controller_guards_reject_non_admin_and_blank_values_without_http_parsing() -> None:
    BaseController.require_admin(True)
    with pytest.raises(Forbidden, match="administrator role"):
        BaseController.require_admin(False)

    assert BaseController.require_nonempty("  renal physiology  ", "question") == "renal physiology"
    with pytest.raises(BadRequest, match="question is required"):
        BaseController.require_nonempty(" \t\n ", "question")
