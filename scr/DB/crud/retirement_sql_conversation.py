"""Conversation-owned checkpoint/fact transaction operations for retirement."""
from sqlalchemy import delete
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.Orchestration.checkpoint_scope import memory_thread_prefix
from scr.stores.access.retirement_exact_rows import exact_owned_rows
from scr.stores.access.retirement_approved_facts import remove_nominal_approved_facts
from scr.stores.access.retirement_memory_state import remove_attributed_memory_state


class ConversationSQL:
    def lock_checkpoints(self, session, binding):
        return tuple(exact_owned_rows(session, CheckpointOwnership, owner=binding.owner_user_id,
                                      site=binding.site, epoch=binding.identity_epoch))

    def verify_checkpoints(self, session, binding, rows):
        for row in rows:
            expected = memory_thread_prefix(owner_user_id=row.owner_user_id, site=row.site,
                channel_id=row.channel_id, identity_epoch=row.identity_epoch)
            if row.prefix != expected or session.get(RetirementCheckpointReceipt,
                    (binding.reference, row.prefix), with_for_update=True) is None:
                raise RetirementOperationConflict('checkpoint cleanup incomplete')

    def remove_approved_facts(self, session, binding):
        return remove_nominal_approved_facts(session, owner=binding.owner_user_id,
                                             site=binding.site, epoch=binding.identity_epoch)

    def remove_memory(self, session, binding):
        return remove_attributed_memory_state(session, owner=binding.owner_user_id,
            site=binding.site, epoch=binding.identity_epoch, reference=binding.reference)

    def remove_checkpoints(self, session, rows):
        return session.execute(delete(CheckpointOwnership).where(
            CheckpointOwnership.prefix.in_([row.prefix for row in rows]))).rowcount
