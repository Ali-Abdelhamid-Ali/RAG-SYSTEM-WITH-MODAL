"""Register verified checkpoint ownership before any checkpoint is written.

Callers own the transaction and must commit before invoking the graph. This
ledger by itself does not fence retirement or prove historical completeness.
"""
import re

from sqlalchemy.exc import IntegrityError

from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.validation import validate_access_user_id
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix

_EPOCH = re.compile(r"\A[0-9a-f]{64}\Z")


def register_checkpoint_scope(session, *, owner_user_id: str, identity_epoch: str, site: str, channel_id: str) -> str:
    """Register one verified account scope, or reject a conflicting binding."""
    validate_access_user_id(owner_user_id)
    if not isinstance(identity_epoch, str) or not _EPOCH.fullmatch(identity_epoch):
        raise ValueError("identity epoch is invalid")
    if any(not isinstance(v, str) or not v or len(v) > 255 for v in (site, channel_id)):
        raise ValueError("checkpoint scope is invalid")
    prefix = memory_thread_prefix(owner_user_id=owner_user_id, site=site, channel_id=channel_id,
                                  identity_epoch=identity_epoch)
    def check(row):
        if (row.owner_user_id, row.identity_epoch, row.site, row.channel_id) != (
            owner_user_id, identity_epoch, site, channel_id
        ):
            raise ValueError("checkpoint scope has a conflicting owner binding")
        return prefix
    existing = session.get(CheckpointOwnership, prefix)
    if existing is not None:
        return check(existing)
    try:
        session.add(CheckpointOwnership(prefix=prefix, owner_user_id=owner_user_id,
            identity_epoch=identity_epoch, site=site, channel_id=channel_id))
        session.flush()
    except IntegrityError as error:
        # The caller must roll back and retry in a fresh transaction.
        raise ValueError("checkpoint scope concurrent conflict; retry transaction") from error
    return prefix


def commit_checkpoint_scope(session_factory, *, owner_user_id: str, identity_epoch: str, site: str, channel_id: str) -> str:
    """Commit the scope before the caller is allowed to write a checkpoint.

    Identity and lifecycle fencing must be established by the caller. A
    registration error propagates; no checkpointer is touched by this helper.
    """
    with session_factory() as session:
        with session.begin():
            return register_checkpoint_scope(session, owner_user_id=owner_user_id,
                identity_epoch=identity_epoch, site=site, channel_id=channel_id)
