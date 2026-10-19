"""Restricted per-site AES key capability; no environment key bytes or defaults."""
import base64
import json
import stat
from pathlib import Path

from contracts.assistant_v2.models import ErrorCode
from contracts.assistant_v2.rules import ContractRefusal


def load_keys(path):
    source = Path(path)
    metadata = source.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077 or metadata.st_size > 65_536:
        raise RuntimeError("secret_file_invalid")
    rows = json.loads(source.read_bytes())
    keys = {}
    for row in rows:
        site, key_id = row["site"], row["key_id"]
        key = base64.b64decode(row["key_b64"], validate=True)
        status = row.get("status", "active")
        if len(key) != 32 or (site, key_id) in keys or status not in {"active", "retiring", "revoked"}:
            raise RuntimeError("secret_file_invalid")
        keys[site, key_id] = (status, key)
    def lookup(site, key_id=None):
        if key_id is not None:
            if (site, key_id) not in keys:
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
            status, key = keys[site, key_id]
            if status == "revoked":
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
            return key_id, key
        active = [(identifier, value[1]) for (tenant, identifier), value in keys.items() if tenant == site and value[0] == "active"]
        if len(active) != 1:
            raise ContractRefusal(ErrorCode.UNAVAILABLE)
        return active[0]
    def decrypt_keys(site):
        return {identifier: key for (tenant, identifier), (status, key) in keys.items()
                if tenant == site and status in {'active', 'retiring'}}
    lookup.decrypt_keys = decrypt_keys
    return lookup
