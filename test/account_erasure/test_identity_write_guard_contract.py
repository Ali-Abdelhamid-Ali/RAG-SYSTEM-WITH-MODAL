"""Keep persisted denial keys and compatibility identities across guard extraction."""
import pytest
from scr.DB import identity_write_guard as guard
from scr.shared import retirement_epoch_contract as keys
from scr.shared.retirement_contract import RetirementOperationConflict, RetirementSubjectRace
from scr.stores.access import retirement_operation as workflow
from scr.stores.access import retirement_completion_contract as completion


def test_old_guard_exports_are_the_same_functions_and_exception_types():
    for name in ('_deny_retired_epoch', '_subject_for_epoch', '_subject_locked',
                 'require_subject_writable', 'lock_retirement_subject', 'require_identity_writable'):
        assert getattr(workflow, name) is getattr(guard, name)
    assert workflow.RetirementSubjectRace is RetirementSubjectRace
    assert issubclass(RetirementSubjectRace, RetirementOperationConflict)


def test_existing_terminal_denial_key_and_wire_bytes_remain_unchanged():
    assert completion.retired_epoch_digest is keys.retired_epoch_digest
    assert completion.canonical_bytes is keys.canonical_bytes
    assert keys.retired_epoch_digest('college.invalid', 'a'*64) == (
        '67af16f1f50695f1a1848d7b277b0f9479c24e4e83048a0655ff0ce715441940')
    assert keys.canonical_bytes(['retired-epoch-v1', 'college.invalid', 'a'*64]) == (
        b'["retired-epoch-v1","college.invalid","aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]')


@pytest.mark.parametrize('site', ['', ' college.invalid', 'college.invalid ', 'college\tinvalid'])
def test_terminal_site_validation_keeps_rejecting_the_same_invalid_values(site):
    with pytest.raises(ValueError, match='terminal site is invalid'):
        keys.retired_epoch_digest(site, 'a'*64)
