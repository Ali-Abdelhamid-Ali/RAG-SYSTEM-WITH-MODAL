"""Compose existing image storage operations for retirement orchestration."""
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence, erase_and_verify_file_images
from scr.integrations.assistant_mobile.question_image_reservation import erase_reserved_image


class RetirementImageStorage:
    def erase_reserved(self, factory, *, root, store, reservation_id, reference):
        return erase_reserved_image(factory, root=root, store=store, reservation_id=reservation_id, reference=reference)

    def erase_verified(self, store, root, evidence):
        return erase_and_verify_file_images(store, root, tuple(QuestionImageEvidence(*item) for item in evidence))
