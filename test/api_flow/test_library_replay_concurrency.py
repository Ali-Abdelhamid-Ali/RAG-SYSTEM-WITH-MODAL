"""One controlled overlap between upload replay and a claim transaction.
Requires the guarded disposable MariaDB fixtures and a once-only outer runner
with a 120-second wall timeout and owned process-group quiescence proof before
database down. Bounded joins detect a stall; they neither cancel SQL nor stop
pytest fixture finalizers. A surviving thread is a failure, not cleanup proof.
The outer runner must retain failure evidence, quiesce its whole owned group,
and only then remove the disposable database. No automatic second attempt.
No retries, sleeps, background ingestion loop, model calls, or SQL kill.

The assertion is success, not a particular deadlock victim or errno. A failure
requires its own evidence; it does not identify the cause of a historical
journey failure. Coordination waits must not manufacture a database deadlock.
"""
from contextvars import ContextVar
from dataclasses import replace
from hashlib import sha256
import json
import threading
from time import monotonic
from uuid import UUID

import pytest

from sqlalchemy import func, select

from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.integrations.library_api import LibraryApiService
from scr.shared.service_auth import ServicePurpose
from scr.stores.library.core import LibraryRepository
from scr.stores.library.contracts import VersionDraft
from scr.stores.library.worker import LibraryWorker

from . import _harness as h
from . import _journey as j
from ._safe_errors import diagnostic
from .test_10_journey import _handled_http_evidence


WAIT_SECONDS = 10.0
JOIN_SECONDS = 25.0


class _NoExternalEdge:
    def __getattr__(self, _name):
        raise AssertionError("claim-only candidate reached an external edge")


class _ReplayClaimCoordination:
    """Pause only after replay owns its first resource lock.

    The worker's entry to the resource operation releases replay before the
    worker attempts SQL. Waiting for that SQL to finish would create a cycle
    in the test itself, because replay still owns the resource lock.
    """

    def __init__(self, wait_seconds):
        self.worker_may_start = threading.Event()
        self._worker_about_to_resource = threading.Event()
        self._guard = threading.Lock()
        self._replay_resource_seen = False
        self._wait_seconds = wait_seconds

    @property
    def replay_resource_seen(self):
        with self._guard:
            return self._replay_resource_seen

    def resource_locked(self, role, acquire):
        if role == "worker":
            self._worker_about_to_resource.set()
            return acquire()
        resource = acquire()
        if role == "replay":
            with self._guard:
                first = not self._replay_resource_seen
                self._replay_resource_seen = True
            if first:
                self.worker_may_start.set()
                if not self._worker_about_to_resource.wait(self._wait_seconds):
                    raise AssertionError("worker-resource-entry-timeout")
        return resource

    def release(self):
        """Unwind coordination only; this cannot cancel a database operation."""
        self.worker_may_start.set()
        self._worker_about_to_resource.set()


@pytest.mark.parametrize("worker_phase", ["claim", "completion"])
def test_existing_upload_replay_and_worker_keep_one_acceptance(db, start_api, monkeypatch, worker_phase):
    api = start_api("native+library", workers=False)
    runtime = api.app.state.rag_library_runtime
    fields = {"course_ref": h.COURSE_REF, "title": "Replay ordering fixture",
              "idempotency_key": j.key("replay-ordering")}
    upload_args = dict(path="/v1/data/documents", purpose=ServicePurpose.LIBRARY,
                       owner=h.STUDENT_A, fields=fields, filename="replay.txt",
                       content=b"Synthetic replay ordering fixture.")

    # No hooks or worker exist for the initial acceptance.
    first_response = j.upload(j.JourneyContext(api, api.runtime), **upload_args)
    if first_response.status_code != 202:
        raise AssertionError("initial-upload-status-not-202")
    first = first_response.json()
    job_id, resource_id, version_id = (UUID(first[name]) for name in
                                       ("job_id", "resource_id", "version_id"))
    request_mark = len(h.RECORDED)  # Only requests after initial acceptance.

    completion_fence = None
    indexed_digest = sha256(b"Synthetic extracted replay source.").hexdigest()
    index_profile = None
    if worker_phase == "completion":
        # Real claim/extraction verification setup, committed before hooks.
        # The overlapping thread below executes actual complete_job once.
        with runtime.session_factory() as session:
            with session.begin():
                repository = LibraryRepository(session)
                initial_claim = repository.claim_next_job(lease_seconds=120, allowed_job_ids=frozenset({job_id}))
                if initial_claim is None or initial_claim.id != job_id:
                    raise AssertionError("completion-setup-claim-mismatch")
                completion_fence = initial_claim.lease_fence
                index_profile = session.get(RagLibraryVersion, version_id).index_profile
                repository.record_extracted_text(job_id=job_id, lease_fence=completion_fence,
                    draft=VersionDraft("Synthetic extracted replay source.", indexed_digest, '{"pages":1}'))
                repository.verify_claimed_index(job_id=job_id, lease_fence=completion_fence,
                    indexed_text_digest=indexed_digest, index_profile=index_profile)

    role = ContextVar("replay_ordering_role", default=None)
    session_marker = object()
    coordination = _ReplayClaimCoordination(WAIT_SECONDS)
    guard = threading.Lock()
    worker_deferred = []
    result = {"replay_status": None, "same_ids": False, "worker_valid": False,
              "error_count": 0, "error_phases": []}
    safe_graphs = []

    def phase_evidence(label, encoded):
        # Fixed framing accepted by the existing strict safe-attachment parser.
        operation, path = {"claim": ("WORKER", "/claim"), "completion": ("WORKER", "/completion"), "replay": ("HTTP", "/replay"),
                           "orchestration": ("HARNESS", "/orchestration"),
                           "counts": ("DATABASE", "/counts")}[label]
        return f"\n[concurrency-{label}] {operation} {path}: safe_exception={encoded}"

    def safe_failure(label, error):
        # Store the projection, never the exception/traceback or its text.
        with guard:
            safe_graphs.append((label, diagnostic(error)))
            result["error_count"] += 1
            result["error_phases"].append(label)

    def wait(event, label):
        if not event.wait(WAIT_SECONDS):
            raise AssertionError(label)

    def factory():
        session = runtime.session_factory()
        current = role.get()
        if current in {"replay", "worker"}:
            session.info[session_marker] = current
        return session

    scoped_runtime = replace(runtime, session_factory=factory)
    monkeypatch.setattr(api.app.state, "rag_library_runtime", scoped_runtime)
    original_stage = LibraryApiService.stage_file
    original_resource = LibraryRepository._resource_locked

    def stage_file(service, **kwargs):
        is_this_replay = (
            service._runtime is scoped_runtime
            and kwargs.get("idempotency_key") == fields["idempotency_key"]
            and kwargs.get("scope") == "private"
            and kwargs.get("actor").owner_user_id == h.STUDENT_A
        )
        if not is_this_replay:
            return original_stage(service, **kwargs)
        token = role.set("replay")
        try:
            return original_stage(service, **kwargs)
        finally:
            role.reset(token)

    def resource_locked(repository, selected_resource_id):
        current = repository._session.info.get(session_marker)
        if current in {"replay", "worker"} and selected_resource_id != resource_id:
            raise AssertionError("resource-target-mismatch")
        return coordination.resource_locked(
            current, lambda: original_resource(repository, selected_resource_id)
        )

    original_claimable = LibraryRepository._claimable_job

    def claimable(repository, conditions, ordering):
        if repository._session.info.get(session_marker) == "worker":
            coordination.release()
        return original_claimable(repository, conditions, ordering)

    monkeypatch.setattr(LibraryRepository, "_claimable_job", claimable)
    monkeypatch.setattr(LibraryApiService, "stage_file", stage_file)
    monkeypatch.setattr(LibraryRepository, "_resource_locked", resource_locked)

    def replay():
        try:
            response = j.upload(j.JourneyContext(api, api.runtime), **upload_args)
            with guard:
                result["replay_status"] = response.status_code
            if response.status_code == 202:
                accepted = response.json()
                same_ids = all(accepted.get(name) == first[name]
                               for name in ("job_id", "resource_id", "version_id"))
                with guard:
                    result["same_ids"] = same_ids
        except BaseException as error:
            safe_failure("replay", error)
        finally:
            coordination.release()

    def claim():
        token = role.set("worker")
        try:
            if worker_phase == "completion":
                with factory() as session:
                    with session.begin():
                        finished = LibraryRepository(session).complete_job(
                            job_id=job_id, lease_fence=completion_fence,
                            indexed_text_digest=indexed_digest, index_profile=index_profile,
                        )
                        valid = (finished.id == job_id and finished.resource_id == resource_id
                                 and finished.version_id == version_id and finished.state == "completed")
            else:
                worker = LibraryWorker(session_factory=factory, pipeline=_NoExternalEdge(),
                                       originals=_NoExternalEdge(), hybrid_qdrant=_NoExternalEdge(),
                                       lease_seconds=120, allowed_job_ids=frozenset({job_id}))
                # Real production _claim + _transaction, exactly once. run_once
                # catches claim errors, so it is intentionally not used here.
                claimed = worker._claim()
                # SKIP LOCKED deliberately defers a resource held by replay.
                # A claim need not succeed on this one pass; it must not mutate
                # or duplicate the still-pending job. Verify after both threads.
                worker_deferred.append(claimed is None)
                valid = True
                if claimed is not None:
                    job, context = claimed
                    valid = (job.id == job_id and job.resource_id == resource_id
                             and job.version_id == version_id and job.kind == "index"
                             and job.lease_fence > 0 and context is not None
                             and context.job_id == job_id and context.resource_id == resource_id
                             and context.version_id == version_id and context.lease_fence == job.lease_fence)
            with guard:
                result["worker_valid"] = bool(valid)
        except BaseException as error:
            safe_failure(worker_phase, error)
        finally:
            coordination.release()
            role.reset(token)

    threads = []
    orchestration_error = None
    try:
        replay_thread = threading.Thread(target=replay, name="replay-ordering-http", daemon=True)
        replay_thread.start()
        threads.append(replay_thread)
        wait(coordination.worker_may_start, "replay-resource-lock-timeout")
        claim_thread = threading.Thread(target=claim, name="replay-ordering-claim", daemon=True)
        claim_thread.start()
        threads.append(claim_thread)
        deadline = monotonic() + JOIN_SECONDS
        for thread in threads:
            thread.join(max(0.0, deadline - monotonic()))
    except BaseException as error:
        orchestration_error = diagnostic(error)
    finally:
        coordination.release()
        deadline = monotonic() + WAIT_SECONDS
        for thread in threads:
            thread.join(max(0.0, deadline - monotonic()))

    if any(thread.is_alive() for thread in threads):
        # No additional queries here. This assertion cannot cancel SQL or
        # prevent pytest fixture finalizers: the once-only 120-second outer
        # runner must quiesce the whole owned PGID before its database down.
        raise AssertionError("candidate-threads-not-quiescent; outer-process-guard-required")
    if orchestration_error is not None:
        raise AssertionError("candidate-orchestration-failed"
                             + phase_evidence("orchestration", orchestration_error)) from None

    try:
        with runtime.session_factory() as session:
            if worker_deferred == [True]:
                pending = session.get(RagLibraryJob, job_id)
                assert pending.state == "pending" and pending.attempts == 0 and pending.lease_fence == 0
                assert pending.lease_expires_at is None
            counts = tuple(session.scalar(select(func.count()).select_from(model))
                           for model in (RagLibraryResource, RagLibraryVersion, RagLibraryJob))
    except BaseException as error:
        raise AssertionError("candidate-counts-failed"
                             + phase_evidence("counts", diagnostic(error))) from None
    result["worker_phase"] = worker_phase
    result["one_resource_version_job"] = counts == (1, 1, 1)
    result["resource_count"], result["version_count"], result["job_count"] = counts
    result["replay_resource_lock_observed"] = coordination.replay_resource_seen
    if not (result["replay_status"] == 202 and result["same_ids"] and result["worker_valid"]
            and result["one_resource_version_job"] and result["error_count"] == 0
            and result["replay_resource_lock_observed"]):
        # Summary contains only fixed flags/enums and numeric status/counts.
        # Complete cause graphs are separate parser-compatible lines, and
        # HTTP victims use the same bounded helper as failed journey steps.
        evidence = "".join(phase_evidence(label, encoded) for label, encoded in safe_graphs)
        evidence += _handled_http_evidence(h.RECORDED[request_mark:])
        raise AssertionError("replay-ordering-summary="
                             + json.dumps(result, sort_keys=True, separators=(",", ":"))
                             + evidence) from None
