"""The persisted conversation key format shared by acceptance and storage."""
import re
from scr.shared.provenance_key import canonical_raven_provenance_key

_EPOCH = re.compile(r'\A[0-9a-f]{64}\Z')


def state_provenance_key(*, owner, site, channel, epoch):
    values = (owner, site, channel, 'state')
    if epoch is not None:
        if not isinstance(epoch, str) or not _EPOCH.fullmatch(epoch):
            raise ValueError('conversation identity epoch is invalid')
        values += ('account-epoch-v2', epoch)
    return canonical_raven_provenance_key(record_type='conversation_state', values=values)
