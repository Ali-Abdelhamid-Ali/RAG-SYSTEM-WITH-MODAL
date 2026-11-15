"""Repair only this retirement's already-cleaned library tombstones."""
from sqlalchemy import delete, select
from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.access.retirement_library_worker import _eligible_jobs
from scr.stores.access.retirement_exact_rows import exact_owned_rows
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
        resources = exact_owned_rows(session, RagLibraryResource, owner=operation.owner_user_id,
            site=operation.site, epoch=operation.identity_epoch, epoch_field='owner_identity_epoch',
            site_field=None, predicates=(RagLibraryResource.scope == 'private',
                RagLibraryResource.publication_state == 'deletion_pending',
                RagLibraryResource.active_version_id.is_(None), ~remaining, ~leased))
        resources = sorted((row for row in resources if row.scope == 'private'
                            and row.publication_state == 'deletion_pending'), key=lambda row: row.id)[:limit]
        repository = LibraryRepository(session)
        for resource in resources:
            session.execute(delete(RagLibrarySearchLease).where(
                RagLibrarySearchLease.resource_id == resource.id,
                RagLibrarySearchLease.expires_at <= now))
            repository.finalize_resource_deletion(resource_id=resource.id)
        return len(resources)
