"""First-admission retries must use rolled-back, independent transactions."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scr.shared.retirement_contract import RetirementOperationConflict, RetirementSubjectRace
from scr.stores.access import retirement_worker_barrier as module


class Sessions:
    def __init__(self, *, commit_error=None):
        self.events = []
        self.commit_error = commit_error

    @contextmanager
    def __call__(self):
        session = SimpleNamespace()
        session.begin = lambda: self.transaction(session)
        self.events.append(("open", session))
        try:
            yield session
        finally:
            self.events.append(("close", session))

    @contextmanager
    def transaction(self, session):
        try:
            yield
        except BaseException:
            self.events.append(("rollback", session))
            raise
        else:
            self.events.append(("commit", session))
            if self.commit_error:
                raise self.commit_error


ARGS = {"site": "site", "owner_user_id": "student@example.com", "identity_epoch": "a" * 64}


def setup_barrier(monkeypatch, tmp_path, outcomes, *, commit_error=None):
    sessions = Sessions(commit_error=commit_error)
    barrier = module.RetirementWorkerBarrier(str(tmp_path), sessions)
    calls = []

    def writable(session, **kwargs):
        calls.append(session)
        outcome = next(outcomes, None)
        if outcome:
            raise outcome

    monkeypatch.setattr(module, "require_identity_writable", writable)
    monkeypatch.setattr(module, "lock_retirement_subject", lambda *a, **k: SimpleNamespace(
        site="site", owner_user_id="student@example.com"))
    return barrier, sessions, calls


def test_subject_race_rolls_back_before_fresh_session_and_rechecks_fence(monkeypatch, tmp_path):
    barrier, sessions, calls = setup_barrier(monkeypatch, tmp_path, iter([RetirementSubjectRace("race")]))
    token = barrier.acquire_worker(**ARGS)
    assert token is not None
    token.close()
    assert len(calls) == 3 and len({id(session) for session in calls}) == 3
    assert [event for event, _ in sessions.events] == [
        "open", "rollback", "close", "open", "commit", "close", "open", "commit", "close"]


def test_retirement_after_race_is_refused_without_taking_lock(monkeypatch, tmp_path):
    barrier, sessions, calls = setup_barrier(monkeypatch, tmp_path, iter([
        RetirementSubjectRace("race"), RetirementOperationConflict("retired")]))
    monkeypatch.setattr(barrier, "_lock", lambda *a, **k: pytest.fail("lock acquired"))
    assert barrier.acquire_worker(**ARGS) is None
    assert len(calls) == 2 and calls[0] is not calls[1]
    assert [event for event, _ in sessions.events] == ["open", "rollback", "close"] * 2


def test_exhausted_races_refuse_without_lock(monkeypatch, tmp_path):
    barrier, sessions, calls = setup_barrier(monkeypatch, tmp_path, iter(
        RetirementSubjectRace("race") for _ in range(4)))
    monkeypatch.setattr(barrier, "_lock", lambda *a, **k: pytest.fail("lock acquired"))
    assert barrier.acquire_worker(**ARGS) is None
    assert len(calls) == 4 and len({id(session) for session in calls}) == 4
    assert [event for event, _ in sessions.events] == ["open", "rollback", "close"] * 4


def test_commit_error_is_not_retried(monkeypatch, tmp_path):
    barrier, sessions, calls = setup_barrier(monkeypatch, tmp_path, iter([]),
                                              commit_error=RetirementSubjectRace("unknown commit"))
    assert barrier.acquire_worker(**ARGS) is None
    assert len(calls) == 1
    assert [event for event, _ in sessions.events] == ["open", "commit", "close"]


@pytest.mark.parametrize("error", [RuntimeError("failure"), KeyboardInterrupt()])
def test_unrelated_failure_and_cancellation_propagate_without_retry(monkeypatch, tmp_path, error):
    barrier, sessions, calls = setup_barrier(monkeypatch, tmp_path, iter([error]))
    with pytest.raises(type(error)):
        barrier.acquire_worker(**ARGS)
    assert len(calls) == 1
    assert [event for event, _ in sessions.events] == ["open", "rollback", "close"]


def test_second_fence_failure_closes_token(monkeypatch, tmp_path):
    barrier, _, calls = setup_barrier(monkeypatch, tmp_path, iter([None, RuntimeError("failure")]))
    token = SimpleNamespace(close=Mock())
    monkeypatch.setattr(barrier, "_lock", lambda *a, **k: token)
    with pytest.raises(RuntimeError):
        barrier.acquire_worker(**ARGS)
    assert len(calls) == 2
    token.close.assert_called_once_with()
