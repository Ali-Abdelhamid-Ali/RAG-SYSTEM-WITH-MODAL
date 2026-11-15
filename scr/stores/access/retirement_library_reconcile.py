"""Repair only this retirement's already-cleaned library tombstones."""
from sqlalchemy import delete, select
from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.access.retirement_library_worker import _eligible_jobs
from scr.stores.library.core import LibraryRepository


def reconcile_retirement_resources(session_factory, *, reference, limit):
    """Use the existing resource finalizer after checking the live subject fence."""
    from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
    with session_factory.begin() as session:
        _eligible_jobs(session, reference, limit)
        operation = session.get(IdentityRetirementOperation, reference)
        now = utc_now()
        remaining = select(RagLibraryVersion.id).where(
            RagLibraryVersion.resource_id == RagLibraryResource.id,
            RagLibraryVersion.state != 'deleted').exists()
        leased = select(RagLibrarySearchLease.id).where(
            RagLibrarySearchLease.resource_id == RagLibraryResource.id,
            RagLibrarySearchLease.expires_at > now).exists()
        resources = list(session.scalars(select(RagLibraryResource).where(
            RagLibraryResource.scope == 'private',
            RagLibraryResource.owner_user_id == operation.owner_user_id,
            RagLibraryResource.owner_identity_epoch == operation.identity_epoch,
            RagLibraryResource.publication_state == 'deletion_pending',
            RagLibraryResource.active_version_id.is_(None), ~remaining, ~leased,
        ).order_by(RagLibraryResource.id).limit(limit).with_for_update(skip_locked=True)))
        repository = LibraryRepository(session)
        for resource in resources:
            session.execute(delete(RagLibrarySearchLease).where(
                RagLibrarySearchLease.resource_id == resource.id,
                RagLibrarySearchLease.expires_at <= now))
            repository.finalize_resource_deletion(resource_id=resource.id)
        return len(resources)
