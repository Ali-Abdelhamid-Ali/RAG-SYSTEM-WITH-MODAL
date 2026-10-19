"""Durable ingestion job schemas."""

from pydantic import BaseModel


class ProcessStatusResponse(BaseModel):
    job_id: str
    status: str
    subject_id: str
    subject_type: str
    error_code: str | None = None
