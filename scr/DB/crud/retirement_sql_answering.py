"""Answering-owned transaction operations for a scoped retirement SQL pass."""
from sqlalchemy import delete
from scr.DB.models.question_image_reservation import QuestionImageReservation
from scr.DB.models.rag_chat_job import RagChatJob
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.shared.retirement_erasure_ports import require_job_data
from scr.DB.identity_rows import exact_owned_rows
from scr.DB.crud import retirement_image_data as images
from scr.stores.access.retirement_mobile_turns import remove_attributed_mobile_turns


class AnsweringSQL:
    def __init__(self, job_data):
        require_job_data(job_data)
        self.job_data = job_data

    reservation_states = staticmethod(images.reservation_states)
    owned_reservations = staticmethod(images.owned_reservations)
    reservations_for_key = staticmethod(images.reservations_for_key)
    jobs_for_key = staticmethod(images.jobs_for_key)
    erase_reserved = staticmethod(images.erase_reserved)
    erase_verified = staticmethod(images.erase_verified)

    def lock_images(self, session, binding):
        rows = exact_owned_rows(session, QuestionImageReservation, owner=binding.owner_user_id,
                                site=binding.site, epoch=binding.identity_epoch)
        return tuple((row.id, row.state) for row in rows)

    def verify_images(self, proof):
        if any(state != 'cleaned' for _, state in proof):
            raise RetirementOperationConflict('image cleanup incomplete')

    def remove_turns(self, session, binding):
        return remove_attributed_mobile_turns(session, owner=binding.owner_user_id,
                                             site=binding.site, epoch=binding.identity_epoch)

    def remove_jobs(self, session, binding):
        ids = [row.id for row in self.job_data.current_jobs(session, binding)]
        return session.execute(delete(RagChatJob).where(RagChatJob.id.in_(ids))).rowcount

    def remove_image_reservations(self, session, ids):
        return session.execute(delete(QuestionImageReservation).where(QuestionImageReservation.id.in_([row[0] for row in ids]))).rowcount
