"""Distinguish persisted mobile turns from unclassified Raven job references."""
from uuid import UUID
from scr.DB.models.mobile_assistant_turn import MobileAssistantTurn
from scr.integrations.raven_job_contract import deterministic_job_id
from scr.shared.mobile_channel import mobile_channel_id, mobile_general_channel_id, mobile_message_id
from scr.stores.access.retirement_operation import RetirementOperationConflict


def classify_job_origin(session, job):
    """A prefix is insufficient: rederive all identifiers from a durable turn."""
    turn = session.get(MobileAssistantTurn, job.id, with_for_update=True)
    if turn is None:
        return 'unclassified'
    try:
        request = UUID(turn.request_id)
        if str(request) != turn.request_id or request.version != 4:
            raise ValueError
        if turn.conversation_id is not None:
            conversation = UUID(turn.conversation_id)
            if str(conversation) != turn.conversation_id or conversation.version != 4:
                raise ValueError
        channel = (mobile_channel_id(turn.site, turn.owner_user_id, turn.course, turn.conversation_id)
                   if turn.course else mobile_general_channel_id(turn.site, turn.owner_user_id, turn.conversation_id))
        message = mobile_message_id(request)
        expected = deterministic_job_id(turn.site, channel, message, 0)
    except (ValueError, TypeError, AttributeError) as error:
        raise RetirementOperationConflict('mobile origin binding invalid') from error
    if (job.kind != 'answer' or job.chat_id is not None or job.source_revision != 0
            or (turn.job_id, turn.owner_user_id, turn.site, turn.channel_id)
            != (job.id, job.owner_user_id, job.site, job.channel_id)
            or channel != turn.channel_id or message != job.question_message_id or expected != job.id):
        raise RetirementOperationConflict('mobile origin binding conflicts')
    return 'mobile_verified'
