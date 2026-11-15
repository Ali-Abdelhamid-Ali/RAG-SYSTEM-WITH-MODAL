"""Apply the library's existing current-name policy to unbound private rows."""
import re
from sqlalchemy import update
from scr.DB.models.rag_library import RagLibraryResource


def bind_unbound_private_resources(session, *, owner_user_id: str, identity_epoch: str) -> int:
    """Bind only this owner's NULL-epoch private rows in the caller transaction."""
    if not isinstance(owner_user_id, str) or not owner_user_id:
        raise ValueError('library owner is required')
    if not isinstance(identity_epoch, str) or not re.fullmatch(r'[0-9a-f]{64}', identity_epoch):
        raise ValueError('library identity epoch is invalid')
    result = session.execute(update(RagLibraryResource).where(
        RagLibraryResource.scope == 'private',
        RagLibraryResource.owner_user_id == owner_user_id,
        RagLibraryResource.owner_identity_epoch.is_(None),
    ).values(owner_identity_epoch=identity_epoch))
    return result.rowcount or 0
