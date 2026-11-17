"""Finalize a narrow, fully attributed SQL retirement without releasing its fence.

This is not an endpoint. The caller must hold the exclusive shared-volume
barrier for the entire call; rollout must cover every relevant HTTP writer.
Unattributed legacy records require separate reconciliation.
"""
from hashlib import sha256
import json
import os
from sqlalchemy import select
from scr.shared.retirement_erasure_ports import ErasurePorts, RetirementBinding

from scr.DB.models.base import utc_timestamp
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.DB.models.retirement_sql_receipt import RetirementSQLReceipt
from scr.DB.models.retirement_semantic_receipt import RetirementSemanticReceipt
from scr.stores.access.retirement_memory_state import remove_attributed_memory_state
from scr.stores.access.retirement_checkpoint_sweep import verify_checkpoint_receipts
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_job_images import erase_current_job_images
from scr.stores.access.retirement_image_coverage import checked_image_counts
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.access.retirement_trace_evidence import require_trace_scope_receipt, require_unchanged_trace_attempts
from scr.stores.access.retirement_raven_manifest import stage_raven_job_manifest
from scr.stores.access.retirement_raven_digest import require_raven_removal_receipt
from scr.stores.access.retirement_worker_barrier import _Lock
from scr.shared.mobile_cache_policy import MAX_POSITIVE_CACHE_SECONDS
from datetime import timedelta


def finalize_retirement_sql(session_factory, *, reference, barrier_token, semantic_root, image_store=None, image_root=None, tenant_scope=None, ports):
    """Delete attributable rows atomically and record counts; retain active subject fence.

    A receipt reference is pseudonymous and still linkable while operation rows
    remain. This pass leaves unbound rows intact rather than guessing.
    """
    if not isinstance(ports, ErasurePorts):
        raise RetirementOperationConflict('retirement SQL provider unavailable')
    ports.validate_sql()
    if not isinstance(barrier_token, _Lock) or barrier_token.fd is None or barrier_token.retirement_reference != reference:
        raise RetirementOperationConflict("exclusive retirement barrier required")
    if not isinstance(semantic_root, str) or not os.path.isdir(semantic_root) or os.path.islink(semantic_root):
        raise RetirementOperationConflict("semantic root unavailable")
    root_hash = sha256(os.path.realpath(semantic_root).encode()).hexdigest()
    # Commit the exact Raven references before any destructive SQL can run.
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        completed = operation is not None and operation.state == "sql_pass_completed"
    if not completed:
        stage_raven_job_manifest(session_factory, reference=reference, barrier_token=barrier_token, job_data=ports.job_data)
    with session_factory.begin() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None:
            raise RetirementOperationConflict("retirement operation unavailable")
        subject = lock_retirement_subject(session, site=operation.site, owner_user_id=operation.owner_user_id)
        operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
        if subject.active_reference != reference:
            raise RetirementOperationConflict("retirement subject fence unavailable")
        require_trace_scope_receipt(session, reference)
        require_unchanged_trace_attempts(session, reference, operation, barrier_token)
        prior = session.get(RetirementSQLReceipt, reference, with_for_update=True)
        if prior is not None:
            if operation.state != "sql_pass_completed":
                raise RetirementOperationConflict("SQL receipt state conflicts")
            return checked_image_counts(prior)
        require_raven_removal_receipt(session, operation, job_data=ports.job_data)
        if operation.state != "known_checkpoints_swept":
            raise RetirementOperationConflict("checkpoint cleanup incomplete")
        drain = session.get(RetirementCacheDrain, reference, with_for_update=True)
        now = session.scalar(select(utc_timestamp()))
        if drain is None or drain.revoked_at is None or drain.started_at is None or drain.not_before is None or drain.not_before < drain.started_at + timedelta(seconds=MAX_POSITIVE_CACHE_SECONDS + 1) or now < drain.not_before:
            raise RetirementOperationConflict("revocation cache drain incomplete")
        binding = RetirementBinding(reference=reference, site=operation.site,
            owner_user_id=operation.owner_user_id, identity_epoch=operation.identity_epoch)
        images = ports.answering_sql.lock_images(session, binding)
        uploads = ports.library_sql.lock_uploads(session, binding)
        checkpoints = ports.conversation_sql.lock_checkpoints(session, binding)
        ports.answering_sql.verify_images(images)
        if advance_retirement_library(session, reference=reference, library_data=ports.library_cycle.library_data) != 'library_jobs_completed':
            raise RetirementOperationConflict('library cleanup incomplete')
        resources = ports.library_sql.preflight_resources(session, binding)
        for version in resources.version_ids:
            receipt = session.get(RetirementSemanticReceipt, (reference, version), with_for_update=True)
            if receipt is None or receipt.root_fingerprint != root_hash:
                raise RetirementOperationConflict('semantic cleanup incomplete')
        verify_checkpoint_receipts(session, binding, checkpoints, conversation_data=ports.conversation_sql)
        browser_counts = ports.browser_sql.remove(session, binding, tenant_scope=tenant_scope)
        approved_count = ports.conversation_sql.remove_approved_facts(session, binding)
        counts = erase_current_job_images(session, binding, image_data=ports.answering_sql, job_data=ports.job_data, store=image_store, root=image_root)
        counts.update(browser_counts)
        counts['approved_facts'] = approved_count
        counts['memory_states'] = remove_attributed_memory_state(session, binding, conversation_data=ports.conversation_sql)
        counts['retrieval_results'] = ports.retrieval.remove_evidence(session, binding)
        counts['message_feedback'] = ports.conversation.remove_evidence(session, binding)
        counts['mobile_turns'] = ports.answering_sql.remove_turns(session, binding)
        counts['jobs'] = ports.answering_sql.remove_jobs(session, binding)
        counts['private_resources'] = ports.library_sql.remove_resources(session, resources.resource_ids)
        counts['checkpoint_ownership'] = ports.conversation_sql.remove_checkpoints(session, checkpoints)
        counts['upload_reservations'] = ports.library_sql.remove_uploads(session, uploads)
        counts['image_reservations'] = ports.answering_sql.remove_image_reservations(session, images)
        operation.state = "sql_pass_completed"
        session.add(RetirementSQLReceipt(reference=reference, counts_json=json.dumps(counts, sort_keys=True)))
        return counts
