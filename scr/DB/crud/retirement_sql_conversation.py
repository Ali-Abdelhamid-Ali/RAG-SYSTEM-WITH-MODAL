"""Conversation-owned checkpoint/fact transaction operations for retirement."""
from sqlalchemy import delete
from scr.DB.models.checkpoint_ownership import CheckpointOwnership
from scr.stores.access.retirement_approved_facts import remove_nominal_approved_facts
from scr.DB.crud import retirement_checkpoint_data as checkpoints, retirement_memory_data as memory


class ConversationSQL:
    def lock_checkpoints(self, session, binding):
        return checkpoints.lock_owned(session, binding)
    checkpoint_bindings = staticmethod(checkpoints.initial_bindings)
    locked_checkpoint_prefixes = staticmethod(checkpoints.locked_prefixes)
    expected_checkpoint_prefix = staticmethod(checkpoints.expected_prefix)
    legacy_checkpoint_prefix = staticmethod(checkpoints.legacy_prefix)
    remove_current_memory = staticmethod(memory.remove_current)
    legacy_memory_rows = staticmethod(memory.legacy_rows)
    remove_legacy_memory = staticmethod(memory.remove_legacy)

    def remove_approved_facts(self, session, binding):
        return remove_nominal_approved_facts(session, owner=binding.owner_user_id,
                                             site=binding.site, epoch=binding.identity_epoch)

    def remove_checkpoints(self, session, rows):
        return session.execute(delete(CheckpointOwnership).where(
            CheckpointOwnership.prefix.in_([row.prefix for row in rows]))).rowcount
