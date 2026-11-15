"""Apply the historical library SET NULL rule within one configured tenant."""
from sqlalchemy import select
from scr.DB.models.rag_library import RagLibraryVersion


def clear_nominal_library_approvals(session, *, owner, site, configured_site):
    """Caller proves this RAG database serves only the configured site.

    Version rows have no site or approver epoch. This preserves every version
    and its approval timestamp; it removes only the exact nominal identity.
    """
    if (not all(isinstance(v, str) and v and v == v.strip() for v in (owner, site, configured_site))
            or site != configured_site):
        raise ValueError('library retirement tenant binding unavailable')
    cursor, count = None, 0
    while True:
        query = select(RagLibraryVersion).where(RagLibraryVersion.approved_by_user_id == owner
            ).order_by(RagLibraryVersion.id).limit(200).with_for_update()
        if cursor is not None: query = query.where(RagLibraryVersion.id > cursor)
        rows = list(session.scalars(query))
        if not rows: break
        for row in rows:
            if row.approved_by_user_id == owner:
                row.approved_by_user_id = None
                count += 1
        cursor = rows[-1].id
        session.flush()
    return count
