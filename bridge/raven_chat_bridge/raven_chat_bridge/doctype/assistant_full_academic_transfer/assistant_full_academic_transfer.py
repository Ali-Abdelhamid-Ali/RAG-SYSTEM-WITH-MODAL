"""Private academic metadata; never generic native REST authority."""
from raven_chat_bridge.doctype_guard import AssistantDocument
from raven_chat_bridge.full_academic_outbox import validate_ledger


class AssistantFullAcademicTransfer(AssistantDocument):
    def validate(self):
        super().validate()
        validate_ledger(self,transfer=True)
