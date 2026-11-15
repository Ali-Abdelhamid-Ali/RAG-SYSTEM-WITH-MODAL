"""Sweep scoped v2 and nominal legacy checkpoints under exclusive worker drain."""
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import RetirementBinding, require_conversation_data
from scr.DB.identity_write_guard import lock_retirement_subject

_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


def _thread_ids(saver, prefix):
    ids = set()
    with saver.conn.cursor() as cursor:
        for table in _TABLES:
            cursor.execute(f"SELECT DISTINCT thread_id FROM {table} WHERE thread_id LIKE %s", (prefix + "%",))
            ids.update(row[0] for row in cursor.fetchall())
    for thread in ids:
        if not isinstance(thread, str) or not thread.startswith(prefix):
            raise RetirementOperationConflict("checkpoint scope result is invalid")
        suffix = thread[len(prefix):]
        if not suffix.isascii() or not suffix.isdecimal() or str(int(suffix)) != suffix:
            raise RetirementOperationConflict("checkpoint thread identifier is invalid")
    return ids


def verify_checkpoint_receipts(session, binding, rows, *, conversation_data):
    require_conversation_data(conversation_data)
    for row in rows:
        if row.prefix != conversation_data.expected_checkpoint_prefix(row) or session.get(
                RetirementCheckpointReceipt, (binding.reference, row.prefix), with_for_update=True) is None:
            raise RetirementOperationConflict('checkpoint cleanup incomplete')


def sweep_retirement_checkpoints(session_factory, *, reference: str, checkpoint_store, barrier_token, conversation_data) -> int:
    """Delete v2 scopes and legacy scopes authorized by the nominal retirement policy."""
    require_conversation_data(conversation_data)
    if getattr(barrier_token, "fd", None) is None or getattr(barrier_token, "retirement_reference", None) != reference:
        raise RetirementOperationConflict("exclusive worker barrier is required")
    with session_factory.begin() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None or operation.state not in {"semantic_swept", "known_checkpoints_swept"}:
            raise RetirementOperationConflict("semantic sweep is incomplete")
        subject = lock_retirement_subject(session, site=operation.site, owner_user_id=operation.owner_user_id)
        operation = session.get(IdentityRetirementOperation, reference, with_for_update=True, populate_existing=True)
        if operation is None or subject.active_reference != reference:
            raise RetirementOperationConflict('retirement subject fence unavailable')
        binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
        bindings = conversation_data.checkpoint_bindings(session, binding)
        scopes = []
        for binding in bindings:
            expected = conversation_data.expected_checkpoint_prefix(binding)
            if binding.prefix != expected:
                raise RetirementOperationConflict("checkpoint ownership scope is invalid")
            scopes.append(binding.prefix)
        legacy = conversation_data.legacy_memory_rows(session, RetirementBinding(
            reference, operation.site, operation.owner_user_id, operation.identity_epoch))
        if legacy:
            drain = session.get(RetirementCacheDrain, reference, with_for_update=True)
            if drain is None or drain.revoked_at is None:
                raise RetirementOperationConflict('committed revocation receipt unavailable')
        for row in legacy:
            scopes.append(conversation_data.legacy_checkpoint_prefix(row))
        scopes = list(dict.fromkeys(scopes))
    present = checkpoint_store.schema_presence()
    if present not in (frozenset(), frozenset(_TABLES)):
        raise RetirementOperationConflict('checkpoint schema is incomplete')
    for prefix in scopes:
        if present:
            with checkpoint_store.open() as saver:
                for thread in _thread_ids(saver, prefix):
                    saver.delete_thread(thread)
                if _thread_ids(saver, prefix):
                    raise RetirementOperationConflict("checkpoint scope cleanup is incomplete")
        with session_factory() as session:
            with session.begin():
                operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
                if operation is None or operation.state not in {"semantic_swept", "known_checkpoints_swept"}:
                    raise RetirementOperationConflict("retirement operation changed")
                if session.get(RetirementCheckpointReceipt, (reference, prefix)) is None:
                    session.add(RetirementCheckpointReceipt(reference=reference, prefix=prefix))
    with session_factory() as session:
        with session.begin():
            operation = session.get(IdentityRetirementOperation, reference, with_for_update=True)
            binding = RetirementBinding(reference, operation.site, operation.owner_user_id, operation.identity_epoch)
            bindings = conversation_data.locked_checkpoint_prefixes(session, binding)
            bindings.extend(conversation_data.legacy_checkpoint_prefix(row)
                            for row in conversation_data.legacy_memory_rows(session, binding))
            if any(session.get(RetirementCheckpointReceipt, (reference, prefix)) is None for prefix in bindings):
                raise RetirementOperationConflict("checkpoint ownership changed during cleanup")
            operation.state = "known_checkpoints_swept"
    return len(scopes)
