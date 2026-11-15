"""A missing library provider must fail before any database access."""
import pytest
from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.access.retirement_library_binding import bind_retirement_library_legacy
from scr.stores.access.retirement_library_worker import _eligible_jobs
from scr.stores.access.retirement_library_cleanup import stage_retirement_library_cleanup
from scr.stores.access.retirement_library_progress import advance_retirement_library
from scr.stores.access.retirement_library_reconcile import reconcile_retirement_resources
from scr.stores.access.retirement_semantic_runner import run_retirement_semantic_sweep
from scr.stores.access.retirement_semantic_sweep import sweep_retired_semantic_version
from scr.stores.access.retirement_upload_runner import run_retirement_upload_recovery


def test_missing_provider_fails_before_database_access():
    def forbidden():
        raise AssertionError('database access attempted')
    calls = (
        lambda: _eligible_jobs(None, 'r', 1, None),
        lambda: bind_retirement_library_legacy(None, reference='r', barrier_token=None, library_data=None),
        lambda: stage_retirement_library_cleanup(None, reference='r', library_data=None),
        lambda: advance_retirement_library(None, reference='r', library_data=None),
        lambda: reconcile_retirement_resources(forbidden, reference='r', limit=1, library_data=None),
        lambda: run_retirement_semantic_sweep(forbidden, reference='r', root='unused', library_data=None),
        lambda: sweep_retired_semantic_version(forbidden, reference='r', version_id=None, root='unused', library_data=None),
        lambda: run_retirement_upload_recovery(forbidden, reference='r', original_store=None, library_data=None),
    )
    for call in calls:
        with pytest.raises(RetirementOperationConflict, match='library provider unavailable'):
            call()
