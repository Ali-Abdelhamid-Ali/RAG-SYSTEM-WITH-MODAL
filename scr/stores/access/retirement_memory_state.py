"""Remove scoped epoch state and receipt-backed nominal legacy state."""
from sqlalchemy import delete, or_, select
from scr.DB.crud.memory_epoch import state_provenance_key
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_legacy_memory import legacy_states
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix


def remove_attributed_memory_state(session, *, owner: str, site: str, epoch: str, reference=None) -> int:
    """Delete matching v2 state and, with a reference, checked nominal legacy state."""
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
    if reference is not None:
        rows = legacy_states(session, owner=owner, site=site)
        for row in rows:
            prefix = memory_thread_prefix(owner_user_id=owner, site=site, channel_id=row.raven_channel_id)
            if session.get(RetirementCheckpointReceipt, (reference, prefix), with_for_update=True) is None:
                raise RetirementOperationConflict('legacy checkpoint cleanup incomplete')
        if rows:
            count += session.execute(delete(UserMemoryFact).where(
                UserMemoryFact.id.in_([row.id for row in rows]))).rowcount
    return count
