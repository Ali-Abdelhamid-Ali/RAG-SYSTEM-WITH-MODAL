"""Conversation-owned scoped memory mutations, in the caller transaction."""
from dataclasses import dataclass
from sqlalchemy import delete, or_, select
from scr.DB.crud.memory_epoch import state_provenance_key
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_legacy_memory import legacy_states


@dataclass(frozen=True, slots=True)
class LegacyState:
    id: object
    user_id: str
    raven_site: str
    raven_channel_id: str


def remove_current(session, binding):
    owner, site, epoch = binding.owner_user_id, binding.site, binding.identity_epoch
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
            if row.user_id != owner or row.owner_identity_epoch is None:
                continue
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


def legacy_rows(session, binding):
    return tuple(LegacyState(row.id, row.user_id, row.raven_site, row.raven_channel_id)
                 for row in legacy_states(session, owner=binding.owner_user_id, site=binding.site))


def remove_legacy(session, rows):
    if not rows:
        return 0
    return session.execute(delete(UserMemoryFact).where(UserMemoryFact.id.in_([row.id for row in rows]))).rowcount
