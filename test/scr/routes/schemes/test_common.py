"""``scr/routes/schemes/common.py``: HTTP schemas shared by the live routes."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from scr.integrations.api_contracts import ApiErrorResponse
from scr.routes.schemes.common import (
    DeleteResponse,
    ErrorResponse,
    HealthResponse,
    JobAcceptedResponse,
    LibraryDeletionResponse,
    MessageResponse,
)


def test_acceptance_and_deletion_defaults_are_the_documented_states() -> None:
    accepted = JobAcceptedResponse(job_id="j-1")
    assert (accepted.status, accepted.file_id, accepted.resource_id, accepted.version_id) == (
        "pending", None, None, None,
    )
    first, second = LibraryDeletionResponse(), LibraryDeletionResponse()
    assert (first.status, first.jobs) == ("deletion_pending", [])
    assert first.jobs is not second.jobs
    assert DeleteResponse().status == "deleted"


def test_message_response_is_closed_and_the_other_envelopes_require_their_fields() -> None:
    assert MessageResponse(status="ok").detail is None
    with pytest.raises(ValidationError):
        MessageResponse.model_validate({"status": "ok", "extra": "x"})
    # The one canonical envelope, not a second shape (P4).
    assert ErrorResponse is ApiErrorResponse
    assert ErrorResponse(error="e", detail="d").request_id is None
    with pytest.raises(ValidationError):
        ErrorResponse.model_validate({"error": "e"})
    with pytest.raises(ValidationError):
        HealthResponse.model_validate({})
