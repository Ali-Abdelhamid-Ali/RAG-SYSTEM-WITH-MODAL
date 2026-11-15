"""Identify legacy state using the historical nominal ownership contract."""
from sqlalchemy import select
from scr.DB.crud.memory_epoch import state_provenance_key
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.stores.access.retirement_operation import RetirementOperationConflict


def legacy_states(session, *, owner, site):
    rows = list(session.scalars(select(UserMemoryFact).where(
        UserMemoryFact.user_id == owner, UserMemoryFact.raven_site == site,
        UserMemoryFact.owner_identity_epoch.is_(None),
        UserMemoryFact.record_type == 'conversation_state',
    ).with_for_update()))
    rows = [row for row in rows if row.user_id == owner and row.raven_site == site]
    for row in rows:
        if (row.kind != 'conversation_state'
                or row.approved_by_user_id is not None or not row.raven_channel_id
                or row.raven_provenance_key != state_provenance_key(
                    owner=owner, site=site, channel=row.raven_channel_id, epoch=None)):
            raise RetirementOperationConflict('legacy conversation state attribution conflicts')
    return rows
