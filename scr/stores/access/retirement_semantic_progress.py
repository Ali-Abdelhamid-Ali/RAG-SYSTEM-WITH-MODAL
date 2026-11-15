"""Check root-specific semantic receipts for every currently provable version.

The caller must independently prove the complete set of historical roots and
fence new writes; this component does not authorize final SQL purge.
"""
from hashlib import sha256
import os
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.shared.retirement_erasure_ports import RetirementBinding
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.shared.retirement_contract import RetirementOperationConflict


def advance_retirement_semantic(session, *, reference: str, root: str, library_data) -> str:
    """Advance only when every provable private version has this root's receipt."""
    if not isinstance(root, str) or not root.strip() or not os.path.isdir(root) or os.path.islink(root):
        raise RetirementOperationConflict("semantic checkpoint root is unavailable")
    state = advance_retirement_library(session, reference=reference, library_data=library_data)
    if state != "library_jobs_completed":
        return state
    operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
    fingerprint = sha256(os.path.realpath(root).encode()).hexdigest()
    binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
    for unbound, versions in library_data.semantic_receipt_groups(session, binding):
        # A tombstone is not evidence assigning legacy checkpoints to an epoch.
        if unbound and versions:
            return "library_jobs_completed"
        for version_id in versions:
            receipt = session.get(RetirementSemanticReceipt, (reference, version_id), with_for_update=True)
            if receipt is None or receipt.root_fingerprint != fingerprint:
                return "library_jobs_completed"
    operation.state = "semantic_swept"
    session.flush()
    return operation.state
