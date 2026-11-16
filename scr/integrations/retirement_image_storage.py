"""Compose existing image storage operations for retirement orchestration."""
from scr.integrations.assistant_mobile.question_image_erasure import QuestionImageEvidence, erase_and_verify_file_images
from scr.integrations.assistant_mobile.question_image_reservation import erase_reserved_image
from scr.integrations.assistant_mobile.question_images import FileMobileImageStore, _key
from scr.integrations.assistant_mobile.question_image_erasure import verify_image_path_absent
import os


class RetirementImageStorage:
    def check_candidates_absent(self, store, root, candidates):
        """Check possible keys without asserting ownership or deleting any entry."""
        if (not isinstance(store, FileMobileImageStore) or not isinstance(root, str)
                or str(store._root) != root or os.path.islink(root) or not os.path.isdir(root)):
            raise ValueError('shared file image store is required')
        for channel, message, index in candidates:
            verify_image_path_absent(store._path(_key(channel, message, index)))

    def erase_reserved(self, factory, *, root, store, reservation_id, reference):
        return erase_reserved_image(factory, root=root, store=store, reservation_id=reservation_id, reference=reference)

    def erase_verified(self, store, root, evidence):
        return erase_and_verify_file_images(store, root, tuple(QuestionImageEvidence(*item) for item in evidence))
