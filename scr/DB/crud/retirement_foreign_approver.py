"""Pseudonymize this account's approval on another owner's retained fact."""
import re
from sqlalchemy import select
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.shared.retirement_contract import RetirementOperationConflict

_ALIAS = re.compile(r'\Aretired-[0-9a-f]{32}@account\.invalid\Z')


def pseudonymize_foreign_fact_approver(session, *, owner, site, retained_alias):
    """Caller proves the alias is the disabled College alias for this event.

    A NULL-site legacy fact has no proven site and is intentionally retained.
    Provenance and approval time are unchanged; fact content stays with its owner.
    """
    if (not isinstance(owner, str) or not owner or owner != owner.strip()
            or not isinstance(site, str) or not site or site != site.strip()
            or not isinstance(retained_alias, str) or not _ALIAS.fullmatch(retained_alias)
            or owner.casefold() == retained_alias.casefold()):
        raise ValueError('retained account alias binding unavailable')
    count, cursor = 0, None
    while True:
        query = select(UserMemoryFact).where(UserMemoryFact.approved_by_user_id == owner,
            UserMemoryFact.raven_site == site, UserMemoryFact.record_type == 'approved_fact'
        ).order_by(UserMemoryFact.id).limit(200).with_for_update()
        if cursor is not None: query = query.where(UserMemoryFact.id > cursor)
        rows = list(session.scalars(query))
        if not rows: break
        for row in rows:
            if row.approved_by_user_id != owner or row.raven_site != site or row.user_id == owner:
                continue
            if not isinstance(row.user_id, str) or row.user_id.casefold() == retained_alias.casefold():
                raise RetirementOperationConflict('retained approver conflicts with fact owner')
            row.approved_by_user_id = retained_alias
            count += 1
        cursor = rows[-1].id
        session.flush()
    return count


class ConversationRemap:
    """Preserve another owner's fact while pseudonymizing its approver."""
    def remap_foreign_approver(self, session, binding, *, retained_alias):
        return pseudonymize_foreign_fact_approver(session, owner=binding.owner_user_id,
            site=binding.site, retained_alias=retained_alias)
