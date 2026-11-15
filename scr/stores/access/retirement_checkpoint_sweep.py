"""Sweep scoped v2 and nominal legacy checkpoints under exclusive worker drain."""
from sqlalchemy import select
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix
from scr.stores.access.retirement_legacy_memory import legacy_states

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


def sweep_retirement_checkpoints(session_factory, *, reference: str, checkpoint_store, barrier_token) -> int:
    """Delete v2 scopes and legacy scopes authorized by the nominal retirement policy."""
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
        bindings = list(session.scalars(select(CheckpointOwnership).where(
            CheckpointOwnership.owner_user_id == operation.owner_user_id,
            CheckpointOwnership.identity_epoch == operation.identity_epoch,
            CheckpointOwnership.site == operation.site,
        )))
        scopes = []
        for binding in bindings:
            expected = memory_thread_prefix(owner_user_id=binding.owner_user_id, site=binding.site,
                                            channel_id=binding.channel_id, identity_epoch=binding.identity_epoch)
            if binding.prefix != expected:
                raise RetirementOperationConflict("checkpoint ownership scope is invalid")
            scopes.append(binding.prefix)
        legacy = legacy_states(session, owner=operation.owner_user_id, site=operation.site)
        if legacy:
            drain = session.get(RetirementCacheDrain, reference, with_for_update=True)
            if drain is None or drain.revoked_at is None:
                raise RetirementOperationConflict('committed revocation receipt unavailable')
        for row in legacy:
            scopes.append(memory_thread_prefix(owner_user_id=row.user_id, site=row.raven_site,
                                               channel_id=row.raven_channel_id))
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
            bindings = list(session.scalars(select(CheckpointOwnership.prefix).where(
                CheckpointOwnership.owner_user_id == operation.owner_user_id,
                CheckpointOwnership.identity_epoch == operation.identity_epoch,
                CheckpointOwnership.site == operation.site,
            ).with_for_update()))
            bindings.extend(memory_thread_prefix(owner_user_id=row.user_id, site=row.raven_site,
                channel_id=row.raven_channel_id) for row in legacy_states(
                    session, owner=operation.owner_user_id, site=operation.site))
            if any(session.get(RetirementCheckpointReceipt, (reference, prefix)) is None for prefix in bindings):
                raise RetirementOperationConflict("checkpoint ownership changed during cleanup")
            operation.state = "known_checkpoints_swept"
    return len(scopes)
