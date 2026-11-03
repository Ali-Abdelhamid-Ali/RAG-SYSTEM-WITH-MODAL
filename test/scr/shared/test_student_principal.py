"""``StudentPrincipal``: the frozen, validated result of a token check (2026-11-02)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

import pytest

from scr.shared.student_principal import PRINCIPAL_CHANNELS, StudentPrincipal

EXPIRES = datetime(2027, 1, 1, tzinfo=UTC)


def test_the_principal_holds_its_fields_and_is_frozen() -> None:
    principal = StudentPrincipal(sub="s@example.invalid", role="student", channel="mobile",
                                 client_id="eye_college_mobile", expires_at=EXPIRES)
    assert (principal.sub, principal.role, principal.channel, principal.client_id, principal.expires_at) == (
        "s@example.invalid", "student", "mobile", "eye_college_mobile", EXPIRES,
    )
    with pytest.raises(FrozenInstanceError):
        principal.sub = "other"  # type: ignore[misc]
    assert PRINCIPAL_CHANNELS == ("mobile", "raven", "web")


@pytest.mark.parametrize("overrides", [
    {"sub": ""}, {"sub": " padded"}, {"client_id": ""}, {"role": "admin"}, {"channel": "sms"},
    {"expires_at": datetime(2027, 1, 1)},
])
def test_an_invalid_field_is_refused(overrides) -> None:
    fields = {"sub": "s@example.invalid", "role": "student", "channel": "web", "client_id": "c", "expires_at": None}
    with pytest.raises(ValueError):
        StudentPrincipal(**{**fields, **overrides})
