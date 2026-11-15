"""Answering-owned transaction operations for a scoped retirement SQL pass."""
from sqlalchemy import delete
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_exact_rows import exact_owned_rows
from scr.stores.access.retirement_job_images import erase_current_job_images
from scr.stores.access.retirement_job_scope import current_retirement_jobs
from scr.stores.access.retirement_mobile_turns import remove_attributed_mobile_turns


class AnsweringSQL:
    def lock_images(self, session, binding):
        rows = exact_owned_rows(session, QuestionImageReservation, owner=binding.owner_user_id,
                                site=binding.site, epoch=binding.identity_epoch)
        return tuple((row.id, row.state) for row in rows)

    def verify_images(self, proof):
        if any(state != 'cleaned' for _, state in proof):
            raise RetirementOperationConflict('image cleanup incomplete')

    def erase_images(self, session, binding, *, store, root):
        return erase_current_job_images(session, binding, store=store, root=root)

    def remove_turns(self, session, binding):
        return remove_attributed_mobile_turns(session, owner=binding.owner_user_id,
                                             site=binding.site, epoch=binding.identity_epoch)

    def remove_jobs(self, session, binding):
        ids = [row.id for row in current_retirement_jobs(session, binding)]
        return session.execute(delete(RagChatJob).where(RagChatJob.id.in_(ids))).rowcount

    def remove_image_reservations(self, session, ids):
        return session.execute(delete(QuestionImageReservation).where(QuestionImageReservation.id.in_([row[0] for row in ids]))).rowcount
