"""Conversation-owned checkpoint cleanup composed into retirement coordination."""
from scr.stores.access.retirement_checkpoint_sweep import sweep_retirement_checkpoints


class ConversationCycle:
    def sweep_checkpoints(self, factory, *, reference, checkpoint_store, lease):
        return sweep_retirement_checkpoints(factory, reference=reference, checkpoint_store=checkpoint_store,
                                            barrier_token=lease)
