"""Library-owned locked trace inventory, without exposing mutable ORM rows."""
from dataclasses import dataclass
from sqlalchemy import select
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion


@dataclass(frozen=True, slots=True)
class IngestionTraceJob:
    job_id: str
    resource_id: str
    version_id: str
    kind: str
    attempts: int
    traceparent: str | None
    created_at: str
    available_at: str


@dataclass(frozen=True, slots=True)
class LibraryTraceRows:
    version_ids: tuple[str, ...]
    ingestion_jobs: tuple[IngestionTraceJob, ...]
    excluded_job_ids: tuple[str, ...]


def trace_inventory_rows(session, binding):
    """Keep the existing query order, locks and NULL-epoch inventory scope."""
    resources = list(session.scalars(select(RagLibraryResource).where(RagLibraryResource.scope == 'private',
        RagLibraryResource.owner_user_id == binding.owner_user_id).with_for_update()))
    resources = [row for row in resources if row.scope == 'private' and row.owner_user_id == binding.owner_user_id]
    ids = [row.id for row in resources if row.owner_identity_epoch in (None, binding.identity_epoch)]
    excluded_resources = [row.id for row in resources if row.owner_identity_epoch not in (None, binding.identity_epoch)]
    excluded = tuple(str(ident) for ident in session.scalars(select(RagLibraryJob.id).where(
        RagLibraryJob.resource_id.in_(excluded_resources), RagLibraryJob.kind.in_(('index', 'reindex')))))
    versions = list(session.scalars(select(RagLibraryVersion).where(
        RagLibraryVersion.resource_id.in_(ids)).with_for_update()))
    jobs = session.scalars(select(RagLibraryJob).where(RagLibraryJob.resource_id.in_(ids),
        RagLibraryJob.kind.in_(('index', 'reindex'))).with_for_update())
    ingestion = tuple(IngestionTraceJob(str(row.id), str(row.resource_id), str(row.version_id),
        row.kind, row.attempts, row.traceparent, str(row.created_at), str(row.available_at)) for row in jobs)
    return LibraryTraceRows(tuple(str(row.id) for row in versions), ingestion, excluded)
