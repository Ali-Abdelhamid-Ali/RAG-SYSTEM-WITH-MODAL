"""Remove only approved facts with a proven nominal/current Raven binding."""
from sqlalchemy import delete, or_, select
from scr.DB.crud.raven_provenance import canonical_raven_provenance_key
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.stores.access.retirement_operation import RetirementOperationConflict


def remove_nominal_approved_facts(session, *, owner, site, epoch):
    """The caller holds the subject fence and owns transaction/rollback.

    NULL epoch is covered only by the approved historical nominal policy; rows
    without a matching site or whose owner differs are left intact.
    """
    if not all(isinstance(v, str) and v and v == v.strip() for v in (owner, site, epoch)):
        raise ValueError('approved fact account binding unavailable')
    cursor, count = None, 0
    while True:
        query = select(UserMemoryFact).where(UserMemoryFact.user_id == owner,
            UserMemoryFact.raven_site == site, UserMemoryFact.record_type == 'approved_fact',
            or_(UserMemoryFact.owner_identity_epoch.is_(None), UserMemoryFact.owner_identity_epoch == epoch)
        ).order_by(UserMemoryFact.id).limit(200).with_for_update()
        if cursor is not None: query = query.where(UserMemoryFact.id > cursor)
        rows = list(session.scalars(query))
        if not rows: break
        ids = []
        for row in rows:
            if (row.user_id, row.raven_site) != (owner, site) or row.owner_identity_epoch not in (None, epoch):
                continue
            try:
                expected = canonical_raven_provenance_key(record_type='approved_fact', values=(
                    owner, site, row.raven_channel_id, row.raven_source_message_id, str(row.id)))
            except ValueError as error:
                raise RetirementOperationConflict('approved fact attribution conflicts') from error
            if (row.raven_provenance_key != expected or row.source_chat_id is not None
                    or row.source_message_id is not None or row.approved_at is None):
                raise RetirementOperationConflict('approved fact attribution conflicts')
            ids.append(row.id)
        cursor = rows[-1].id
        if ids: count += session.execute(delete(UserMemoryFact).where(UserMemoryFact.id.in_(ids))).rowcount
    return count
