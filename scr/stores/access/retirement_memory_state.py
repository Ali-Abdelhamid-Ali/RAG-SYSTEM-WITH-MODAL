"""Remove conversation-state rows explicitly bound to one account epoch."""
from sqlalchemy import delete, or_, select
from scr.DB.crud.memory_epoch import state_provenance_key
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.stores.access.retirement_operation import RetirementOperationConflict


def remove_attributed_memory_state(session, *, owner: str, site: str, epoch: str) -> int:
    """Reject unbound rows, preserve other epochs/sites, delete only proven v2 state."""
    count, cursor = 0, None
    while True:
        query = select(UserMemoryFact).where(or_(UserMemoryFact.user_id == owner,
            UserMemoryFact.approved_by_user_id == owner)).order_by(UserMemoryFact.id).limit(200).with_for_update()
        if cursor is not None:
            query = query.where(UserMemoryFact.id > cursor)
        rows = list(session.scalars(query))
        if not rows:
            break
        selected = []
        for row in rows:
            if row.approved_by_user_id == owner:
                raise RetirementOperationConflict('memory approver attribution requires reconciliation')
            if row.user_id != owner or row.owner_identity_epoch is None:
                raise RetirementOperationConflict('memory identity requires reconciliation')
            if row.owner_identity_epoch != epoch or row.raven_site != site:
                continue
            if (row.record_type != 'conversation_state' or row.approved_by_user_id is not None
                    or not isinstance(row.raven_channel_id, str) or not row.raven_channel_id
                    or row.raven_provenance_key != state_provenance_key(
                        owner=owner, site=site, channel=row.raven_channel_id, epoch=epoch)):
                raise RetirementOperationConflict('memory state attribution requires reconciliation')
            selected.append(row.id)
        cursor = rows[-1].id
        if selected:
            count += session.execute(delete(UserMemoryFact).where(UserMemoryFact.id.in_(selected))).rowcount
    return count
