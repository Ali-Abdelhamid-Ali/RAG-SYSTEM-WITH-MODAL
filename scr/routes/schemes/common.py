"""Shared HTTP-only Pydantic schemas."""

from pydantic import BaseModel, ConfigDict, Field

# One error envelope (P4, 2026-10-06).  This module used to declare its own
# ``ErrorResponse`` (``error: str`` required, ``detail: str`` only), a second
# shape a client could not parse with the first.  No route or response model
# ever referenced it, so the rendered OpenAPI is unchanged; the name survives
# only as the canonical ``ApiErrorResponse``, which ``scr.main``'s handlers
# emit.
from scr.integrations.api_contracts import ApiErrorResponse as ErrorResponse  # noqa: F401  (re-export)


class JobAcceptedResponse(BaseModel):
    job_id: str
    status: str = "pending"
    file_id: str | None = None
    resource_id: str | None = None
    version_id: str | None = None


class DeleteResponse(BaseModel):
    status: str = "deleted"


class MessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    detail: str | None = None


class HealthResponse(BaseModel):
    status: str


class LibraryDeletionResponse(BaseModel):
    """Durable cleanup jobs created after a library resource is withdrawn."""

    status: str = "deletion_pending"
    jobs: list[JobAcceptedResponse] = Field(default_factory=list)
