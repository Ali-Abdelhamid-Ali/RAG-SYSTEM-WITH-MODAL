"""Finalize a narrow, fully attributed SQL retirement without releasing its fence.

This is not an endpoint. The caller must hold the exclusive shared-volume
barrier for the entire call; rollout must cover every relevant HTTP writer.
Unattributed legacy records require separate reconciliation.
"""
from hashlib import sha256
import json
import os
from sqlalchemy import delete, func, or_, select

from scr.DB.models.base import utc_timestamp
from scr.DB.models.browser_session import BrowserAuthFamily, BrowserAuthIdentity
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.private_upload_reservation import PrivateUploadReservation
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict, lock_retirement_subject
from scr.stores.access.retirement_mobile_turns import remove_attributed_mobile_turns
from scr.stores.access.retirement_memory_state import remove_attributed_memory_state
from scr.stores.access.retirement_answer_evidence import remove_attributed_answer_evidence
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_raven_digest import current_raven_manifest_document, require_raven_removal_receipt
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix
from scr.shared.mobile_cache_policy import MAX_POSITIVE_CACHE_SECONDS
from datetime import timedelta


def _exists(session, model, predicate):
    return session.scalar(select(func.count()).select_from(model).where(predicate)) != 0


def finalize_retirement_sql(session_factory, *, reference, barrier_token, semantic_root):
    """Delete attributable rows atomically and record counts; retain active subject fence.

    A receipt reference is pseudonymous and still linkable while operation rows
    remain. This pass deliberately refuses unbound rows rather than guessing.
    """
    if not isinstance(barrier_token, _Lock) or barrier_token.fd is None or barrier_token.retirement_reference != reference:
        raise RetirementOperationConflict("exclusive retirement barrier required")
    if not isinstance(semantic_root, str) or not os.path.isdir(semantic_root) or os.path.islink(semantic_root):
        raise RetirementOperationConflict("semantic root unavailable")
    root_hash = sha256(os.path.realpath(semantic_root).encode()).hexdigest()
    # Commit the exact Raven references before any destructive SQL can run.
    stage_raven_job_manifest(session_factory, reference=reference, barrier_token=barrier_token)
    with session_factory.begin() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None:
            raise RetirementOperationConflict("retirement operation unavailable")
        subject = lock_retirement_subject(session, site=operation.site, owner_user_id=operation.owner_user_id)
        operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
        if subject.active_reference != reference:
            raise RetirementOperationConflict("retirement subject fence unavailable")
        prior = session.get(RetirementSQLReceipt, reference, with_for_update=True)
        if prior is not None:
            if operation.state != "sql_pass_completed":
                raise RetirementOperationConflict("SQL receipt state conflicts")
            return json.loads(prior.counts_json)
        if current_raven_manifest_document(session, operation)["items"]:
            require_raven_removal_receipt(session, operation)
        if operation.state != "known_checkpoints_swept":
            raise RetirementOperationConflict("checkpoint cleanup incomplete")
        drain = session.get(RetirementCacheDrain, reference, with_for_update=True)
        now = session.scalar(select(utc_timestamp()))
        if drain is None or drain.revoked_at is None or drain.started_at is None or drain.not_before is None or drain.not_before < drain.started_at + timedelta(seconds=MAX_POSITIVE_CACHE_SECONDS + 1) or now < drain.not_before:
            raise RetirementOperationConflict("revocation cache drain incomplete")
        owner, site, epoch = operation.owner_user_id, operation.site, operation.identity_epoch
        # No name-wide deletion is allowed if any relevant row has no epoch.
        ambiguous = (
            (RagChatJob, (RagChatJob.owner_user_id == owner) & (RagChatJob.owner_identity_epoch.is_(None))),
            (RagLibraryResource, (RagLibraryResource.scope == "private") & (RagLibraryResource.owner_user_id == owner) & (RagLibraryResource.owner_identity_epoch.is_(None))),
            (BrowserAuthFamily, BrowserAuthFamily.owner_user_id == owner),
            (BrowserAuthIdentity, BrowserAuthIdentity.owner_user_id == owner),
        )
        if any(_exists(session, model, predicate) for model, predicate in ambiguous):
            raise RetirementOperationConflict("unattributed legacy rows require reconciliation")
        if _exists(session, RagChatJob, (RagChatJob.owner_user_id == owner) & (RagChatJob.site == site) & (RagChatJob.owner_identity_epoch != epoch)):
            raise RetirementOperationConflict("another account epoch has jobs")
        if _exists(session, RagLibraryResource, (RagLibraryResource.scope == "private") & (RagLibraryResource.owner_user_id == owner) & (RagLibraryResource.owner_identity_epoch != epoch)):
            raise RetirementOperationConflict("another account epoch has resources")
        if _exists(session, QuestionImageReservation, (QuestionImageReservation.site == site) & (QuestionImageReservation.owner_user_id == owner) & (QuestionImageReservation.identity_epoch == epoch) & (QuestionImageReservation.state != "cleaned")):
            raise RetirementOperationConflict("image cleanup incomplete")
        if advance_retirement_library(session, reference=reference) != "library_jobs_completed":
            raise RetirementOperationConflict("library cleanup incomplete")
        resource_ids = list(session.scalars(select(RagLibraryResource.id).where(RagLibraryResource.scope == "private", RagLibraryResource.owner_user_id == owner, RagLibraryResource.owner_identity_epoch == epoch).with_for_update()))
        versions = list(session.scalars(select(RagLibraryVersion.id).where(RagLibraryVersion.resource_id.in_(resource_ids)).with_for_update()))
        # Creator/approver identifiers carry no epoch, including on another
        # student's private resources. Never rewrite unbound provenance.
        if _exists(session, RagLibraryResource, (RagLibraryResource.created_by_user_id == owner) & (~RagLibraryResource.id.in_(resource_ids))):
            raise RetirementOperationConflict("unattributed resource provenance requires reconciliation")
        if _exists(session, RagLibraryVersion, or_(RagLibraryVersion.created_by_user_id == owner,
                RagLibraryVersion.approved_by_user_id == owner) & (~RagLibraryVersion.resource_id.in_(resource_ids))):
            raise RetirementOperationConflict("unattributed version provenance requires reconciliation")
        for version in versions:
            receipt = session.get(RetirementSemanticReceipt, (reference, version), with_for_update=True)
            if receipt is None or receipt.root_fingerprint != root_hash:
                raise RetirementOperationConflict("semantic cleanup incomplete")
        bindings = list(session.scalars(select(CheckpointOwnership).where(CheckpointOwnership.site == site, CheckpointOwnership.owner_user_id == owner, CheckpointOwnership.identity_epoch == epoch).with_for_update()))
        for binding in bindings:
            if binding.prefix != memory_thread_prefix(owner_user_id=binding.owner_user_id, site=binding.site, channel_id=binding.channel_id, identity_epoch=binding.identity_epoch) or session.get(RetirementCheckpointReceipt, (reference, binding.prefix), with_for_update=True) is None:
                raise RetirementOperationConflict("checkpoint cleanup incomplete")
        counts = {}
        def remove(label, model, predicate):
            counts[label] = session.execute(delete(model).where(predicate)).rowcount
        counts["memory_states"] = remove_attributed_memory_state(session, owner=owner, site=site, epoch=epoch)
        counts.update(remove_attributed_answer_evidence(session, owner=owner, site=site, epoch=epoch))
        counts["mobile_turns"] = remove_attributed_mobile_turns(session, owner=owner, site=site, epoch=epoch)
        remove("jobs", RagChatJob, (RagChatJob.site == site) & (RagChatJob.owner_user_id == owner) & (RagChatJob.owner_identity_epoch == epoch))
        remove("private_resources", RagLibraryResource, RagLibraryResource.id.in_(resource_ids))
        remove("checkpoint_ownership", CheckpointOwnership, (CheckpointOwnership.site == site) & (CheckpointOwnership.owner_user_id == owner) & (CheckpointOwnership.identity_epoch == epoch))
        remove("upload_reservations", PrivateUploadReservation, (PrivateUploadReservation.site == site) & (PrivateUploadReservation.owner_user_id == owner) & (PrivateUploadReservation.identity_epoch == epoch))
        remove("image_reservations", QuestionImageReservation, (QuestionImageReservation.site == site) & (QuestionImageReservation.owner_user_id == owner) & (QuestionImageReservation.identity_epoch == epoch))
        operation.state = "sql_pass_completed"
        session.add(RetirementSQLReceipt(reference=reference, counts_json=json.dumps(counts, sort_keys=True)))
        return counts
