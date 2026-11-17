"""Compose the existing joined feedback/job reads without owning delivery policy."""
from sqlalchemy import select
from scr.DB.crud.student_feedback_events import eligible_feedback
from scr.DB.models.identity_retirement_operation import IdentityRetirementSubject
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.student_feedback_event import StudentFeedbackEvent
from scr.shared.feedback_job_binding import FeedbackJobBinding


class SQLFeedbackJobProjection:
    @staticmethod
    def candidate_statement(now):
        return (select(StudentFeedbackEvent.id, RagChatJob.site, RagChatJob.owner_user_id, RagChatJob.owner_identity_epoch)
            .join(RagChatJob, RagChatJob.id == StudentFeedbackEvent.job_id)
            .where(*eligible_feedback(now), RagChatJob.owner_identity_epoch.is_not(None),
                ~select(IdentityRetirementSubject.site).where(
                    IdentityRetirementSubject.site == RagChatJob.site,
                    IdentityRetirementSubject.owner_user_id == RagChatJob.owner_user_id,
                    IdentityRetirementSubject.active_reference.is_not(None)).exists())
            .order_by(StudentFeedbackEvent.created_at, StudentFeedbackEvent.id).limit(1))

    @staticmethod
    def lock_statement(event_id):
        return (select(RagChatJob.site, RagChatJob.owner_user_id, RagChatJob.owner_identity_epoch)
            .join(StudentFeedbackEvent, StudentFeedbackEvent.job_id == RagChatJob.id)
            .where(StudentFeedbackEvent.id == event_id).with_for_update())

    def candidate(self, session, *, now):
        row = session.execute(self.candidate_statement(now)).first()
        return None if row is None else FeedbackJobBinding(*row)

    def lock_binding(self, session, *, event_id):
        row = session.execute(self.lock_statement(event_id)).first()
        return None if row is None else FeedbackJobBinding(event_id, *row)
