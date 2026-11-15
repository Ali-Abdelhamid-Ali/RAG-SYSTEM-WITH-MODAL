"""Sweep only proven v2 checkpoint scopes while holding exclusive worker drain."""
from sqlalchemy import select
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.identity_retirement_operation import IdentityRetirementOperation
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix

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
    """Delete proven v2 scopes and record receipts; never infer legacy ownership."""
    if getattr(barrier_token, "fd", None) is None or getattr(barrier_token, "retirement_reference", None) != reference:
        raise RetirementOperationConflict("exclusive worker barrier is required")
    with session_factory() as session:
        operation = session.get(IdentityRetirementOperation, reference)
        if operation is None or operation.state not in {"semantic_swept", "known_checkpoints_swept"}:
            raise RetirementOperationConflict("semantic sweep is incomplete")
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
    for prefix in scopes:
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
            if any(session.get(RetirementCheckpointReceipt, (reference, prefix)) is None for prefix in bindings):
                raise RetirementOperationConflict("checkpoint ownership changed during cleanup")
            operation.state = "known_checkpoints_swept"
    return len(scopes)
