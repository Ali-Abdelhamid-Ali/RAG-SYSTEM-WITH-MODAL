"""Versioned conversation-state identity without relabeling legacy rows."""
import re
from uuid import uuid5
from .raven_provenance import canonical_raven_provenance_key

_EPOCH = re.compile(r'\A[0-9a-f]{64}\Z')


def state_provenance_key(*, owner, site, channel, epoch):
    values = (owner, site, channel, 'state')
    if epoch is not None:
        if not isinstance(epoch, str) or not _EPOCH.fullmatch(epoch):
            raise ValueError('conversation identity epoch is invalid')
        values += ('account-epoch-v2', epoch)
    return canonical_raven_provenance_key(record_type='conversation_state', values=values)


def state_id_for_epoch(state_id, epoch):
    if epoch is None:
        return state_id
    if not isinstance(epoch, str) or not _EPOCH.fullmatch(epoch):
        raise ValueError('conversation identity epoch is invalid')
    return uuid5(state_id, 'account-epoch-v2:' + epoch)
