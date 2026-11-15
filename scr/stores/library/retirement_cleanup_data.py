"""Scoped library cleanup job selection and worker execution."""
from sqlalchemy import and_, or_, select
from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.DB.identity_rows import exact_owned_rows


def eligible_jobs(session, binding, limit):
    resources = exact_owned_rows(session, RagLibraryResource, owner=binding.owner_user_id,
        site=binding.site, epoch=binding.identity_epoch, epoch_field='owner_identity_epoch',
        site_field=None, predicates=(RagLibraryResource.scope == 'private',))
    resource_ids = [row.id for row in resources if row.scope == 'private']
    now = utc_now()
    return tuple(session.scalars(select(RagLibraryJob.id).join(
        RagLibraryResource, RagLibraryResource.id == RagLibraryJob.resource_id).join(
        RagLibraryVersion, (RagLibraryVersion.id == RagLibraryJob.version_id)
        & (RagLibraryVersion.resource_id == RagLibraryResource.id)).where(
        RagLibraryResource.id.in_(resource_ids), RagLibraryJob.kind == 'cleanup',
        or_(and_(RagLibraryJob.state == 'pending', RagLibraryJob.available_at <= now),
            and_(RagLibraryJob.state == 'processing', RagLibraryJob.lease_expires_at.is_not(None),
                 RagLibraryJob.lease_expires_at <= now)),
    ).order_by(RagLibraryJob.id).limit(limit).with_for_update()))


def run_cleanup_jobs(session_factory, *, jobs, original_store, hybrid_qdrant, semantic_root):
    from scr.stores.library.worker import LibraryWorker
    worker = LibraryWorker(session_factory=session_factory, pipeline=None, originals=original_store,
                           hybrid_qdrant=hybrid_qdrant, allowed_cleanup_job_ids=frozenset(jobs),
                           semantic_checkpoint_root=semantic_root)
    for _ in jobs:
        outcome = worker.run_once()
        if outcome.outcome != 'completed':
            break
