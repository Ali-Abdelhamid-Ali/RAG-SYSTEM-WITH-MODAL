"""Apply the library's existing current-name policy to unbound private rows."""
import re
from sqlalchemy import select, update
from scr.DB.models.rag_library import RagLibraryResource


def bind_unbound_private_resources(session, *, owner_user_id: str, identity_epoch: str) -> int:
    """Bind only this owner's NULL-epoch private rows in the caller transaction."""
    if not isinstance(owner_user_id, str) or not owner_user_id:
        raise ValueError('library owner is required')
    if not isinstance(identity_epoch, str) or not re.fullmatch(r'[0-9a-f]{64}', identity_epoch):
        raise ValueError('library identity epoch is invalid')
    rows = session.scalars(select(RagLibraryResource).where(
        RagLibraryResource.scope == 'private',
        RagLibraryResource.owner_user_id == owner_user_id,
        RagLibraryResource.owner_identity_epoch.is_(None),
    ).with_for_update())
    ids = [row.id for row in rows if row.scope == 'private' and row.owner_user_id == owner_user_id
           and row.owner_identity_epoch is None]
    if not ids:
        return 0
    result = session.execute(update(RagLibraryResource).where(
        RagLibraryResource.id.in_(ids), RagLibraryResource.owner_identity_epoch.is_(None),
    ).values(owner_identity_epoch=identity_epoch))
    return result.rowcount or 0
