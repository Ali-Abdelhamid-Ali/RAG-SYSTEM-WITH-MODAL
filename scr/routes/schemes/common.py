"""Shared HTTP-only Pydantic schemas."""

from pydantic import BaseModel, ConfigDict, Field


class ErrorResponse(BaseModel):
    error: str
    detail: str
    request_id: str | None = None


class JobAcceptedResponse(BaseModel):
    job_id: str
    status: str = "pending"
    file_id: str | None = None
    resource_id: str | None = None


class DeleteResponse(BaseModel):
    status: str = "deleted"


class MessageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str
    detail: str | None = None


class HealthResponse(BaseModel):
    status: str
