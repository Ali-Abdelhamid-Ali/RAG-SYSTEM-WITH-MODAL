"""Reject crossed library foreign keys before resource cascades."""
from sqlalchemy import or_, select
from scr.DB.models.rag_library import RagLibraryJob, RagLibrarySearchLease, RagLibraryVersion
from scr.stores.access.retirement_operation import RetirementOperationConflict


def require_consistent_library_children(session, resource_ids):
    """Keep every child whose resource/version relationship is not exact."""
    if not resource_ids:
        return
    for child in (RagLibraryJob, RagLibrarySearchLease):
        rows = session.execute(select(child.resource_id, RagLibraryVersion.resource_id).join(
            RagLibraryVersion, RagLibraryVersion.id == child.version_id).where(or_(
                child.resource_id.in_(resource_ids), RagLibraryVersion.resource_id.in_(resource_ids)),
                or_(child.resource_id.is_(None), child.resource_id != RagLibraryVersion.resource_id)
            ).with_for_update().limit(1)).first()
        if rows is not None:
            raise RetirementOperationConflict('library child resource/version binding conflicts')
