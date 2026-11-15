"""Advance retirement only on durable evidence from the existing library worker.

This proves library job completion, not upload fencing, historical ownership,
checkpoint erasure, or the safety of the existing user-wide SQL purge.
"""
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_tombstone import is_cleaned_version
from scr.stores.access.retirement_upload_progress import private_uploads_settled


def advance_retirement_library(session, *, reference: str) -> str:
    """Keep cleaning until matching resources have complete cleanup receipts."""
    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
    if operation is None or operation.state not in {"cleaning", "library_jobs_completed", "semantic_swept", "known_checkpoints_swept"}:
        raise RetirementOperationConflict("retirement cleanup has not been staged")
    if not private_uploads_settled(session, operation):
        operation.state = "cleaning"
        return operation.state
    resources = list(session.scalars(select(RagLibraryResource).where(
        RagLibraryResource.scope == "private", RagLibraryResource.owner_user_id == operation.owner_user_id,
    ).order_by(RagLibraryResource.id).with_for_update()))
    for resource in resources:
        versions = list(session.scalars(select(RagLibraryVersion).where(
            RagLibraryVersion.resource_id == resource.id
        ).with_for_update()))
        if resource.owner_identity_epoch is None:
            if resource.publication_state != "deleted" or any(not is_cleaned_version(v) for v in versions):
                operation.state = "cleaning"
                return operation.state
        elif resource.owner_identity_epoch != operation.identity_epoch:
            continue
        if resource.publication_state != "deleted" or resource.active_version_id is not None:
            operation.state = "cleaning"
            return operation.state
        if session.scalar(select(RagLibrarySearchLease.id).where(
            RagLibrarySearchLease.resource_id == resource.id
        ).limit(1)) is not None:
            operation.state = "cleaning"
            return operation.state
        if session.scalar(select(RagLibraryJob.id).where(
            RagLibraryJob.resource_id == resource.id,
            RagLibraryJob.kind.in_(("index", "reindex")),
            RagLibraryJob.state.in_(("pending", "processing"))
        ).with_for_update().limit(1)) is not None:
            operation.state = "cleaning"
            return operation.state
        for version in versions:
            if not is_cleaned_version(version):
                operation.state = "cleaning"
                return operation.state
            cleanup_jobs = list(session.scalars(select(RagLibraryJob).where(
                RagLibraryJob.resource_id == resource.id, RagLibraryJob.version_id == version.id,
                RagLibraryJob.kind == "cleanup"
            ).with_for_update()))
            if not cleanup_jobs or any(job.state != "completed" for job in cleanup_jobs):
                operation.state = "cleaning"
                return operation.state
    operation.state = "library_jobs_completed"
    session.flush()
    return operation.state
