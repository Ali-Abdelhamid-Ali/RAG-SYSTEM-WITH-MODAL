"""Check root-specific semantic receipts for every currently provable version.

The caller must independently prove the complete set of historical roots and
fence new writes; this component does not authorize final SQL purge.
"""
from hashlib import sha256
import os
from sqlalchemy import select
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_operation import RetirementOperationConflict


def advance_retirement_semantic(session, *, reference: str, root: str, library_data) -> str:
    """Advance only when every provable private version has this root's receipt."""
    if not isinstance(root, str) or not root.strip() or not os.path.isdir(root) or os.path.islink(root):
        raise RetirementOperationConflict("semantic checkpoint root is unavailable")
    state = advance_retirement_library(session, reference=reference, library_data=library_data)
    if state != "library_jobs_completed":
        return state
    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
    fingerprint = sha256(os.path.realpath(root).encode()).hexdigest()
    resources = session.scalars(select(RagLibraryResource).where(
        RagLibraryResource.scope == "private", RagLibraryResource.owner_user_id == operation.owner_user_id,
    ).with_for_update())
    for resource in resources:
        if resource.owner_identity_epoch not in {None, operation.identity_epoch}:
            continue
        versions = list(session.scalars(select(RagLibraryVersion.id).where(
            RagLibraryVersion.resource_id == resource.id
        ).with_for_update()))
        # A tombstone is not evidence assigning legacy checkpoints to an epoch.
        if resource.owner_identity_epoch is None and versions:
            return "library_jobs_completed"
        for version_id in versions:
            receipt = session.get(RetirementSemanticReceipt, (reference, version_id), with_for_update=True)
            if receipt is None or receipt.root_fingerprint != fingerprint:
                return "library_jobs_completed"
    operation.state = "semantic_swept"
    session.flush()
    return operation.state
