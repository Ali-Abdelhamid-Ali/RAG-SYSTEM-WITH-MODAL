"""Library-owned semantic target reads and filesystem operations."""
from sqlalchemy import select
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.library.retirement_tombstone import is_cleaned_version
from scr.stores.library.semantic_checkpoint_cleanup import remove_semantic_checkpoint_scope
from scr.stores.library.semantic_scope_lock import semantic_version_lock


def version_ids(session, binding):
    return list(session.scalars(select(RagLibraryVersion.id).join(
        RagLibraryResource, RagLibraryResource.id == RagLibraryVersion.resource_id
    ).where(RagLibraryResource.scope == 'private',
        RagLibraryResource.owner_user_id == binding.owner_user_id,
        RagLibraryResource.owner_identity_epoch == binding.identity_epoch,
    ).order_by(RagLibraryVersion.id)))


def receipt_version_groups(session, binding):
    resources = session.scalars(select(RagLibraryResource).where(
        RagLibraryResource.scope == 'private', RagLibraryResource.owner_user_id == binding.owner_user_id,
    ).with_for_update())
    for resource in resources:
        if resource.owner_identity_epoch not in {None, binding.identity_epoch}:
            continue
        versions = list(session.scalars(select(RagLibraryVersion.id).where(
            RagLibraryVersion.resource_id == resource.id).with_for_update()))
        yield resource.owner_identity_epoch is None, versions


def checked_digest(session, binding, version_id, operation_valid):
    version = session.get(RagLibraryVersion, version_id, with_for_update=True)
    if not operation_valid or version is None:
        raise RetirementOperationConflict('semantic sweep target is unavailable')
    resource = session.get(RagLibraryResource, version.resource_id, with_for_update=True)
    if (resource is None or resource.scope != 'private' or resource.owner_user_id != binding.owner_user_id
        or resource.owner_identity_epoch != binding.identity_epoch or resource.publication_state != 'deleted'
        or not is_cleaned_version(version)):
        raise RetirementOperationConflict('semantic sweep ownership or tombstone is unverified')
    jobs = list(session.scalars(select(RagLibraryJob).where(
        RagLibraryJob.version_id == version_id, RagLibraryJob.kind == 'cleanup').with_for_update()))
    if not jobs or any(job.state != 'completed' for job in jobs):
        raise RetirementOperationConflict('semantic sweep cleanup is incomplete')
    active = session.scalar(select(RagLibraryJob.id).where(
        RagLibraryJob.version_id == version_id, RagLibraryJob.kind.in_(('index', 'reindex')),
        RagLibraryJob.state.in_(('pending', 'processing'))).with_for_update().limit(1))
    lease = session.scalar(select(RagLibrarySearchLease.id).where(
        RagLibrarySearchLease.version_id == version_id).with_for_update().limit(1))
    if active is not None or lease is not None:
        raise RetirementOperationConflict('semantic sweep still has live work')
    return version.original_digest


def scope_lock(root, version_id):
    return semantic_version_lock(root, version_id)


def remove_scope(*, root, version_id, digest):
    return remove_semantic_checkpoint_scope(root=root, version_id=version_id, original_digest=digest)
