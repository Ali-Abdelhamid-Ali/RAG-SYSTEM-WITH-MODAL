"""Library-owned operations composed into the retirement state machine."""
from scr.stores.access.retirement_library_binding import bind_retirement_library_legacy
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_semantic_runner import run_retirement_semantic_sweep
from scr.stores.access.retirement_upload_runner import run_retirement_upload_recovery


class LibraryCycle:
    def __init__(self, library_data):
        self.library_data = library_data

    def recover_uploads(self, factory, *, reference, original_store):
        return run_retirement_upload_recovery(factory, reference=reference, original_store=original_store, library_data=self.library_data)

    def bind_and_stage(self, session, *, reference, lease, state, retry_failed):
        bound = bind_retirement_library_legacy(session, reference=reference, barrier_token=lease, library_data=self.library_data)
        if state == 'accepted' or bound or (state == 'cleaning' and retry_failed):
            stage_retirement_library_cleanup(session, reference=reference, library_data=self.library_data)

    def advance(self, session, *, reference):
        return advance_retirement_library(session, reference=reference, library_data=self.library_data)

    def sweep_semantic(self, factory, *, reference, root):
        return run_retirement_semantic_sweep(factory, reference=reference, root=root, library_data=self.library_data)
