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


"""Pseudonymize retained library provenance after the terminal college handshake."""
from sqlalchemy import select, update
from scr.DB.models.rag_library import RagLibraryResource, RagLibraryVersion
from scr.shared.retirement_contract import RETAINED_ALIAS as _ALIAS


def remap_nominal_library_creators(session, *, owner, site, configured_site, retained_alias):
    """Caller proves this DB's tenant and the committed disabled College alias.

    Preserve resources, versions, content, original owners and timestamps. SQL
    selection can use a case-insensitive collation; update only byte-exact IDs.
    """
    if (not all(isinstance(value, str) and value and value == value.strip()
                for value in (owner, site, configured_site, retained_alias))
            or configured_site != site or not _ALIAS.fullmatch(retained_alias)
            or owner.casefold() == retained_alias.casefold()):
        raise ValueError('library retained identity binding unavailable')
    counts = {}
    for model, label in ((RagLibraryResource, 'library_resources'), (RagLibraryVersion, 'library_versions')):
        count, cursor = 0, None
        while True:
            query = select(model.id, model.created_by_user_id).where(model.created_by_user_id == owner
                ).order_by(model.id).limit(200).with_for_update()
            if cursor is not None: query = query.where(model.id > cursor)
            rows = session.execute(query).all()
            if not rows: break
            ids = [row.id for row in rows if row.created_by_user_id == owner]
            if ids:
                values = {'created_by_user_id': retained_alias}
                if model is RagLibraryResource:
                    values['updated_at'] = RagLibraryResource.updated_at
                count += session.execute(update(model).where(model.id.in_(ids)).values(**values)).rowcount
            cursor = rows[-1].id
        counts[label] = count
    return counts


class LibraryRemap:
    """Preserve shared resources and versions while remapping nominal provenance."""
    def clear_approvals(self, session, binding, *, configured_site):
        return clear_nominal_library_approvals(session, owner=binding.owner_user_id,
            site=binding.site, configured_site=configured_site)

    def remap_creators(self, session, binding, *, configured_site, retained_alias):
        return remap_nominal_library_creators(session, owner=binding.owner_user_id,
            site=binding.site, configured_site=configured_site, retained_alias=retained_alias)
