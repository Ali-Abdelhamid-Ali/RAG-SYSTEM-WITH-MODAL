"""Remove scoped state only after legacy checkpoint receipts are verified."""
from scr.DB.models.retirement_checkpoint_receipt import RetirementCheckpointReceipt
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import require_conversation_data


def remove_attributed_memory_state(session, binding, *, conversation_data):
    require_conversation_data(conversation_data)
    count = conversation_data.remove_current_memory(session, binding)
    rows = conversation_data.legacy_memory_rows(session, binding)
    for row in rows:
        prefix = conversation_data.legacy_checkpoint_prefix(row)
        if session.get(RetirementCheckpointReceipt, (binding.reference, prefix), with_for_update=True) is None:
            raise RetirementOperationConflict('legacy checkpoint cleanup incomplete')
    return count + conversation_data.remove_legacy_memory(session, rows)
