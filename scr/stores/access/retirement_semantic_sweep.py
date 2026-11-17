"""Targeted semantic sweep with durable per-version evidence.

The caller supplies the proven shared root. This cannot prove that an old root
was never used, nor fence writers on another filesystem or unmodified workers.
"""
from hashlib import sha256
import os
from uuid import UUID
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import RetirementBinding, require_library_data


def sweep_retired_semantic_version(session_factory, *, reference: str, version_id: UUID, root: str, library_data) -> None:
    """Delete one verified historical scope, then commit its root-specific receipt."""
    require_library_data(library_data)
    if not isinstance(root, str) or not root.strip() or not os.path.isdir(root) or os.path.islink(root):
        raise RetirementOperationConflict("semantic checkpoint root is unavailable")
    if not isinstance(version_id, UUID):
        raise RetirementOperationConflict("semantic checkpoint version is invalid")
    fingerprint = sha256(os.path.realpath(root).encode()).hexdigest()
    # Lock order is filesystem then SQL, matching the worker's writer/cleanup.
    with library_data.semantic_scope_lock(root, version_id):
        with session_factory() as session:
            with session.begin():
                operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
                valid = operation is not None and operation.state in {'cleaning', 'library_jobs_completed', 'semantic_swept'}
                binding = (RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
                           if operation is not None else None)
                digest = library_data.semantic_checked_digest(session, binding, version_id, valid)
                receipt = session.get(RetirementSemanticReceipt, (reference, version_id), with_for_update=True)
                if receipt is not None and receipt.root_fingerprint != fingerprint:
                    raise RetirementOperationConflict("semantic sweep root changed; reconciliation required")
                library_data.semantic_remove_scope(root=root, version_id=version_id, digest=digest)
                if receipt is None:
                    session.add(RetirementSemanticReceipt(reference=reference, version_id=version_id,
                                                          root_fingerprint=fingerprint))
