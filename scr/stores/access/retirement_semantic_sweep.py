"""Targeted semantic sweep with durable per-version evidence.

The caller supplies the proven shared root. This cannot prove that an old root
was never used, nor fence writers on another filesystem or unmodified workers.
"""
from hashlib import sha256
import os
from uuid import UUID
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibrarySearchLease, RagLibraryVersion
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_tombstone import is_cleaned_version
from scr.stores.library.semantic_checkpoint_cleanup import remove_semantic_checkpoint_scope
from scr.stores.library.semantic_scope_lock import semantic_version_lock


def sweep_retired_semantic_version(session_factory, *, reference: str, version_id: UUID, root: str) -> None:
    """Delete one verified historical scope, then commit its root-specific receipt."""
    if not isinstance(root, str) or not root.strip() or not os.path.isdir(root) or os.path.islink(root):
        raise RetirementOperationConflict("semantic checkpoint root is unavailable")
    if not isinstance(version_id, UUID):
        raise RetirementOperationConflict("semantic checkpoint version is invalid")
    fingerprint = sha256(os.path.realpath(root).encode()).hexdigest()
    # Lock order is filesystem then SQL, matching the worker's writer/cleanup.
    with semantic_version_lock(root, version_id):
        with session_factory() as session:
            with session.begin():
                operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
                version = session.get(RagLibraryVersion, version_id, with_for_update=True)
                if operation is None or operation.state not in {"cleaning", "library_jobs_completed", "semantic_swept"} or version is None:
                    raise RetirementOperationConflict("semantic sweep target is unavailable")
                resource = session.get(RagLibraryResource, version.resource_id, with_for_update=True)
                if (resource is None or resource.scope != "private" or resource.owner_user_id != operation.owner_user_id
                    or resource.owner_identity_epoch != operation.identity_epoch or resource.publication_state != "deleted"
                    or not is_cleaned_version(version)):
                    raise RetirementOperationConflict("semantic sweep ownership or tombstone is unverified")
                jobs = list(session.scalars(select(RagLibraryJob).where(
                    RagLibraryJob.version_id == version_id, RagLibraryJob.kind == "cleanup"
                ).with_for_update()))
                if not jobs or any(job.state != "completed" for job in jobs):
                    raise RetirementOperationConflict("semantic sweep cleanup is incomplete")
                active = session.scalar(select(RagLibraryJob.id).where(
                    RagLibraryJob.version_id == version_id, RagLibraryJob.kind.in_(("index", "reindex")),
                    RagLibraryJob.state.in_(("pending", "processing"))
                ).with_for_update().limit(1))
                lease = session.scalar(select(RagLibrarySearchLease.id).where(
                    RagLibrarySearchLease.version_id == version_id
                ).with_for_update().limit(1))
                if active is not None or lease is not None:
                    raise RetirementOperationConflict("semantic sweep still has live work")
                receipt = session.get(RetirementSemanticReceipt, (reference, version_id), with_for_update=True)
                if receipt is not None and receipt.root_fingerprint != fingerprint:
                    raise RetirementOperationConflict("semantic sweep root changed; reconciliation required")
                remove_semantic_checkpoint_scope(root=root, version_id=version_id, original_digest=version.original_digest)
                if receipt is None:
                    session.add(RetirementSemanticReceipt(reference=reference, version_id=version_id,
                                                          root_fingerprint=fingerprint))
