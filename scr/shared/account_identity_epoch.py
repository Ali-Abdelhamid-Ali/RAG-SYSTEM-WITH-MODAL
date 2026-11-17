"""Stable account-incarnation digest shared across identity adapters."""
from hashlib import sha256
from scr.library_errors import LibraryConflict


def identity_epoch_digest(*, owner_user_id: str, created: str) -> str:
    """Preserve the existing UTF-8 owner and stripped creation byte format."""
    if not all(isinstance(value, str) and value.strip() for value in (owner_user_id, created)):
        raise LibraryConflict("identity epoch input is invalid")
    return sha256(f"{owner_user_id}|{created.strip()}".encode("utf-8")).hexdigest()
