"""Terminal cleanup is scoped, retryable, and never hides unknown delivery."""
from uuid import uuid4

import pytest

from scr.trace_attempt_ledger import TraceAttemptLedger
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_trace_artifacts import remove_accepted_trace_artifacts


def attempt(ledger, *, epoch='a' * 64, accepted=True):
    value = ledger.begin(site='college', owner='synthetic@example.invalid', epoch=epoch,
        project_fingerprint='b' * 64, root_id=uuid4(), job_id=uuid4(), kind='answer')
    if accepted:
        ledger.accepted(value)
    return value


def scope(ledger, epoch='a' * 64):
    return ledger.subject_digest(site='college', owner='synthetic@example.invalid', epoch=epoch)


def test_batches_and_replay_preserve_other_incarnation(tmp_path):
    ledger = TraceAttemptLedger(str(tmp_path))
    for _ in range(3):
        attempt(ledger)
    attempt(ledger, epoch='c' * 64)
    digest = scope(ledger)
    assert remove_accepted_trace_artifacts(ledger, digest, batch_size=2) == {'removed': 2, 'complete': False}
    assert remove_accepted_trace_artifacts(ledger, digest) == {'removed': 1, 'complete': True}
    assert remove_accepted_trace_artifacts(ledger, digest) == {'removed': 0, 'complete': True}
    assert len(ledger.list_scope_digest(scope(ledger, 'c' * 64))) == 1


def test_unknown_prevents_even_first_batch_deletion(tmp_path):
    ledger = TraceAttemptLedger(str(tmp_path))
    attempt(ledger)
    attempt(ledger, accepted=False)
    with pytest.raises(RetirementOperationConflict):
        remove_accepted_trace_artifacts(ledger, scope(ledger), batch_size=1)
    assert len(ledger.list_scope_digest(scope(ledger))) == 2


def test_interrupted_unlink_resumes_without_raw_identity(tmp_path, monkeypatch):
    ledger = TraceAttemptLedger(str(tmp_path))
    attempt(ledger)
    attempt(ledger)
    digest = scope(ledger)
    import scr.stores.access.retirement_trace_artifacts as module
    original = module.os.unlink
    calls = 0

    def interrupted(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError('synthetic disk interruption')
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(module.os, 'unlink', interrupted)
        with pytest.raises(OSError):
            remove_accepted_trace_artifacts(ledger, digest)
    assert remove_accepted_trace_artifacts(ledger, digest) == {'removed': 1, 'complete': True}


def test_symlink_record_is_refused_without_touching_target(tmp_path):
    ledger = TraceAttemptLedger(str(tmp_path))
    item = attempt(ledger)
    directory = tmp_path / '.retirement-trace-attempts'
    target = tmp_path / 'protected'
    target.write_text('protected')
    (directory / item[0]).unlink()
    (directory / item[0]).symlink_to(target)
    with pytest.raises(OSError):
        remove_accepted_trace_artifacts(ledger, scope(ledger))
    assert target.read_text() == 'protected'


@pytest.mark.parametrize('digest', ['../escape', '', None, 'a' * 63])
def test_invalid_scope_refused(tmp_path, digest):
    with pytest.raises(ValueError):
        remove_accepted_trace_artifacts(TraceAttemptLedger(str(tmp_path)), digest)
