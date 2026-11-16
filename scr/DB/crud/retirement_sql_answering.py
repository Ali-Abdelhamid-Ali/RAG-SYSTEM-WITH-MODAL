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
    def __init__(self, job_data, image_storage):
        require_job_data(job_data)
        if any(not callable(getattr(image_storage, name, None)) for name in ('erase_reserved', 'erase_verified', 'check_candidates_absent')):
            raise RetirementOperationConflict('retirement image storage unavailable')
        self.job_data, self.image_storage = job_data, image_storage

    reservation_states = staticmethod(images.reservation_states)
    owned_reservations = staticmethod(images.owned_reservations)
    reservations_for_key = staticmethod(images.reservations_for_key)
    jobs_for_key = staticmethod(images.jobs_for_key)
    def erase_reserved(self, factory, *, root, store, reservation_id, reference):
        return self.image_storage.erase_reserved(factory, root=root, store=store,
                                                  reservation_id=reservation_id, reference=reference)

    def erase_verified(self, store, root, evidence):
        return self.image_storage.erase_verified(store, root, evidence)

    def check_candidates_absent(self, store, root, candidates):
        return self.image_storage.check_candidates_absent(store, root, candidates)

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
