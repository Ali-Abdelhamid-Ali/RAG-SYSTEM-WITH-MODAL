"""``scr/routes/schemes/project.py``: the admin academic-resource contract."""
from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from scr.routes.schemes.project import AcademicResourceResponse, PublicationRequest


def test_publication_request_is_closed_and_types_the_optional_version() -> None:
    version = uuid4()
    parsed = PublicationRequest.model_validate({"published": True, "version_id": str(version)})
    assert parsed.version_id == version and isinstance(parsed.version_id, UUID)
    assert PublicationRequest.model_validate({"published": False}).version_id is None
    for body in ({"published": True, "exam_id": "e-1"}, {"published": True, "version_id": "v-1"}, {}):
        with pytest.raises(ValidationError):
            PublicationRequest.model_validate(body)


def test_academic_resource_response_leaves_exam_id_unset_by_default() -> None:
    body = {
        "resource_id": "r-1",
        "resource_type": "material",
        "title": "t",
        "course_offering_id": "c-1",
        "published": False,
        "status": "ready",
        "created_at": "2026-10-06T00:00:00Z",
    }
    assert AcademicResourceResponse.model_validate(body).exam_id is None
