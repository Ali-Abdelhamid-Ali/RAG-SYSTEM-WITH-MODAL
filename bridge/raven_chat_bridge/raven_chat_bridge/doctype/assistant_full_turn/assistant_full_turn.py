"""Private Full metadata ledger; generic native access remains denied."""
from raven_chat_bridge.doctype_guard import AssistantDocument
from raven_chat_bridge import full_turns as owner


class AssistantFullTurn(AssistantDocument):
    def validate(self):
        super().validate()
        owner.validate_turn(self)
