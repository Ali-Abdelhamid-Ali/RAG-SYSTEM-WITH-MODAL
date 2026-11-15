"""Immutable job metadata captured before retirement removes source rows."""
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TraceAnswerJob:
    job_id: str
    kind: str
    channel_id: str
    traceparent: str | None
    accepted_at: str | None


@dataclass(frozen=True, slots=True)
class JobTraceInventory:
    answer_jobs: tuple[TraceAnswerJob, ...]
    excluded_job_ids: tuple[str, ...]
