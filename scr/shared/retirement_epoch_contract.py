"""Stable terminal identity fingerprint and canonical wire value encoding."""
from hashlib import sha256
import json
from scr.shared.retirement_contract import EPOCH as _EPOCH


def canonical_bytes(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode()


def _site(value):
    if (not isinstance(value, str) or not value or value != value.strip() or len(value) > 255
            or any(character.isspace() or ord(character) < 33 or ord(character) == 127 for character in value)):
        raise ValueError('terminal site is invalid')
    return value


def retired_epoch_digest(site, epoch):
    """Retain a denial fingerprint after raw identity/operation records are pruned.

    The epoch already binds the canonical User name and creation. The fingerprint
    deliberately contains no raw owner and still fences an old authenticated
    request after its original operation has been removed.
    """
    _site(site)
    if not isinstance(epoch, str) or not _EPOCH.fullmatch(epoch):
        raise ValueError('terminal epoch is invalid')
    return sha256(canonical_bytes(['retired-epoch-v1', site, epoch])).hexdigest()
