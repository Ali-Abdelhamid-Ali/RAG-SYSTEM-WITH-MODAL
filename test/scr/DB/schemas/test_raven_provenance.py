"""Mirrors strict native reference validation in ``schemas/raven_provenance.py``."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from scr.DB.schemas.raven_provenance import RavenMessageRef


def test_native_reference_rejects_whitespace_and_control_identifier_forms() -> None:
    reference = RavenMessageRef(owner_user_id="student@example.invalid", site="raven.localhost", channel_id="thread", message_id="message")
    assert reference.message_id == "message"
    with pytest.raises(ValidationError):
        RavenMessageRef(owner_user_id="student@example.invalid", site="raven.localhost", channel_id=" thread", message_id="message")
    with pytest.raises(ValidationError):
        RavenMessageRef(owner_user_id="student@example.invalid", site="raven.localhost", channel_id="thread", message_id="bad\nmessage")
