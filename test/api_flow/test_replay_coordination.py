"""Real coordination helper, synthetic resource operations; no DB or sockets."""
import threading

import pytest

from .test_library_replay_concurrency import _ReplayClaimCoordination


def _replay_thread(coordination, acquire):
    returned = threading.Event()
    errors = []

    def replay():
        try:
            coordination.resource_locked("replay", acquire)
            returned.set()
        except BaseException as error:
            errors.append(type(error))

    thread = threading.Thread(target=replay, daemon=True)
    thread.start()
    return thread, returned, errors


def _finish(coordination, thread):
    coordination.release()
    thread.join(2)
    assert not thread.is_alive(), "synthetic coordination thread did not finish"


def test_worker_entry_releases_replay_before_its_resource_operation_completes():
    coordination = _ReplayClaimCoordination(2)
    operations = []

    def replay_acquire():
        assert not coordination.worker_may_start.is_set()
        operations.append("replay-lock-acquired")
        return object()

    thread, returned, errors = _replay_thread(coordination, replay_acquire)
    try:
        assert coordination.worker_may_start.wait(2)
        assert not returned.is_set()

        def worker_acquire():
            # This operation cannot finish until replay releases its lock.
            # Signalling after acquire() instead of before would fail here.
            assert returned.wait(2), "worker SQL entered before replay was released"
            operations.append("worker-lock-acquired")
            return "worker-resource"

        assert coordination.resource_locked("worker", worker_acquire) == "worker-resource"
    finally:
        _finish(coordination, thread)
    assert errors == []
    assert operations == ["replay-lock-acquired", "worker-lock-acquired"]
    assert coordination.replay_resource_seen


def test_worker_resource_error_still_releases_the_waiting_replay():
    coordination = _ReplayClaimCoordination(2)
    thread, returned, errors = _replay_thread(coordination, object)
    try:
        assert coordination.worker_may_start.wait(2)

        def refused():
            raise RuntimeError("synthetic resource refusal")

        with pytest.raises(RuntimeError, match="synthetic resource refusal"):
            coordination.resource_locked("worker", refused)
        assert returned.wait(2)
    finally:
        _finish(coordination, thread)
    assert errors == []


def test_failed_first_replay_lock_does_not_claim_the_worker_can_start():
    coordination = _ReplayClaimCoordination(2)

    def refused():
        raise RuntimeError("synthetic replay refusal")

    with pytest.raises(RuntimeError, match="synthetic replay refusal"):
        coordination.resource_locked("replay", refused)
    assert not coordination.worker_may_start.is_set()
    assert not coordination.replay_resource_seen


def test_error_unwind_releases_a_replay_waiting_for_a_worker_that_never_starts():
    coordination = _ReplayClaimCoordination(2)
    thread, returned, errors = _replay_thread(coordination, object)
    try:
        assert coordination.worker_may_start.wait(2)
        assert not returned.is_set()
        coordination.release()
        assert returned.wait(2)
    finally:
        _finish(coordination, thread)
    assert errors == []


def test_missing_worker_is_an_explicit_coordination_timeout():
    coordination = _ReplayClaimCoordination(0)
    with pytest.raises(AssertionError, match="^worker-resource-entry-timeout$"):
        coordination.resource_locked("replay", object)
    assert coordination.replay_resource_seen
    coordination.release()


def test_other_sessions_do_not_signal_or_wait_for_this_schedule():
    coordination = _ReplayClaimCoordination(0)
    resource = object()
    assert coordination.resource_locked(None, lambda: resource) is resource
    assert not coordination.worker_may_start.is_set()
    assert not coordination.replay_resource_seen
