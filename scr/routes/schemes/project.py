"""Admin-only academic resource schemas."""

from pydantic import BaseModel, ConfigDict, Field


class PublicationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    published: bool


class AcademicResourceResponse(BaseModel):
    resource_id: str
    resource_type: str
    title: str
    course_offering_id: str
    published: bool
    status: str
    created_at: str
    exam_id: str | None = None
