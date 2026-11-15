"""Answering-owned image operations composed into retirement coordination."""
from scr.stores.access.retirement_image_runner import run_retirement_image_cleanup
from scr.stores.access.retirement_job_images import erase_current_job_images


class AnsweringCycle:
    def preflight_images(self, session, operation):
        return erase_current_job_images(session, operation, preflight=True)

    def cleanup_images(self, factory, *, reference, image_store, image_root):
        return run_retirement_image_cleanup(factory, reference=reference, image_store=image_store, image_root=image_root)
