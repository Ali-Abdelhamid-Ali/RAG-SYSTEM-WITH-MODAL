"""Versioned scope names shared by the checkpointer and ownership ledger."""
from hashlib import sha256
import json
import re

_EPOCH = re.compile(r"\A[0-9a-f]{64}\Z")


def memory_thread_prefix(*, owner_user_id: str, site: str, channel_id: str, identity_epoch: str | None = None) -> str:
    if any(not isinstance(value, str) or not value for value in (owner_user_id, site, channel_id)):
        raise ValueError("native memory scope is required")
    if identity_epoch is None:
        scope = ["raven-memory-v1", owner_user_id, site, channel_id]
    else:
        if not isinstance(identity_epoch, str) or not _EPOCH.fullmatch(identity_epoch):
            raise ValueError("native memory identity epoch is invalid")
        scope = ["raven-memory-v2", owner_user_id, site, channel_id, identity_epoch]
    digest = sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()
    return "raven-memory-" + digest + ":"


def memory_thread_id(*, owner_user_id: str, site: str, channel_id: str, selection_epoch: int,
                     identity_epoch: str | None = None) -> str:
    if type(selection_epoch) is not int or selection_epoch < 0:
        raise ValueError("native memory selection epoch is invalid")
    return memory_thread_prefix(owner_user_id=owner_user_id, site=site, channel_id=channel_id,
                                identity_epoch=identity_epoch) + str(selection_epoch)
