"""The LMS sync is the primary library source; manual uploads are a closed fallback.

api-flow-marker: m13-manual-upload-gate-v1

The owner's decision of 2026-10-13 («خلي الأساسي هو المزامنة من الـLMS مش إن
حد يرفع»).  With ``RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED=false`` (the
production default, ``infrastructure/production/compose.yml``):

* every route that stages a new file or URL by hand, or re-indexes one by
  hand, answers 503 ``manual_upload_disabled`` -- after the signed gate
  verified the request (an unsigned one is still 401) and before FastAPI
  decodes its body (``DownstreamProbe`` never sees it) -- and stages nothing;
* reading and management (trees, lists, chapters) keep working;
* the LMS sync still runs: the notice route accepts the bridge's notice, the
  real composition root builds the sync, and the real worker publishes the
  LMS course's lessons and files into the library.

The open case (the code default, and the isolated stack's) is the whole
journey of ``test_10_journey.py``, which runs every manual-upload step with
``ctx.manual_uploads`` true.
"""
from __future__ import annotations

import warnings
from uuid import uuid4

import pytest
from qdrant_client import QdrantClient
from sqlalchemy import select, text

from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibraryResource
from scr.integrations.library_api import MANUAL_UPLOAD_STATE
from scr.integrations.lms_sync_app import build_lms_sync
from scr.stores.library.contracts import LMS_SYNC_APPROVER, LmsSyncTargets, canonical_lms_course_ref
from scr.stores.library.pipeline import LibraryIndexPipeline
from scr.stores.library.worker import LibraryWorker
from test.scr.stores.library.test_lms_sync import (
    COURSE,
    FakeLms,
    _HashEmbedder,
    _HybridEmbedder,
    _MemoryDenseStore,
    _MemoryHybridStore,
)

from . import _harness as h
from . import _journey as j

CLOSED = {"RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED": "false"}
_GATED_PATH_PREFIXES = ("/v1/data/documents", "/v1/admin/academic-resources")


def _closed_context(api) -> j.JourneyContext:
    ctx = j.JourneyContext(api=api, runtime=api.runtime, manual_uploads=False)
    j.bootstrap(ctx)
    return ctx


def _library_rows(api) -> tuple[int, int, int]:
    with api.app.state.raven_chat_session_factory() as session:
        return tuple(
            session.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()
            for table in ("rag_library_resources", "rag_library_versions", "rag_library_jobs")
        )


@pytest.mark.parametrize("label", h.RUNTIME_LABELS)
def test_a_closed_fallback_refuses_every_manual_upload_after_the_signature(db, start_api, label) -> None:
    api = start_api(label, ledger=False, env=CLOSED)
    assert getattr(api.app.state, MANUAL_UPLOAD_STATE) is False
    ctx = _closed_context(api)
    before = _library_rows(api) if ctx.library else None
    h.DownstreamProbe.entered.clear()

    # The four journey steps, each asserting the canonical 503 envelope.
    j.submit_document(ctx)
    j.admin_submit_resource(ctx)
    j.admin_submit_web(ctx)
    j.admin_reindex(ctx)

    # Refused before FastAPI decoded a body: nothing downstream of the gate ran.
    assert [entry for entry in h.DownstreamProbe.entered if entry[1].startswith(_GATED_PATH_PREFIXES)] == []
    if ctx.library:
        assert _library_rows(api) == before, "a closed manual upload staged library rows"

    # The signature is still checked first: an unsigned upload is a 401, not a 503.
    body, content_type = j.multipart({"course_ref": h.COURSE_REF, "idempotency_key": j.key("unsigned")},
                                     filename="n.txt", content=b"text", media_type="text/plain")
    j.refused(ctx, api.call("POST", "/v1/data/documents", body=body, content_type=content_type, sign=False), 401)
    # Gated before any identity lookup, so a student on the moderator route
    # learns only that manual uploads are closed.
    response = j.upload(ctx, path="/v1/admin/academic-resources", purpose=j.LIB_ADMIN, owner=h.STUDENT_A,
                        fields={"course_ref": h.COURSE_REF, "chapter_ref": h.CHAPTER, "idempotency_key": j.key("s")},
                        filename="s.txt", content=b"student")
    j.manual_upload_off(ctx, response)


def test_reading_and_management_stay_open_while_manual_uploads_are_closed(db, start_api) -> None:
    api = start_api("native+library", ledger=False, env=CLOSED)
    ctx = _closed_context(api)

    j.library_tree(ctx)
    j.admin_tree(ctx)
    j.admin_create_chapter(ctx)
    files = j.ok(api.call("GET", "/v1/data/my-files", purpose=j.LIB, owner=h.STUDENT_A,
                          params={"course_ref": h.COURSE_REF}))
    assert files["items"] == []
    resources = j.ok(j.moderator(ctx, "GET", "/v1/admin/academic-resources", params={"course_ref": h.COURSE_REF}))
    assert resources["items"] == []
    # A management route on a resource that does not exist is its ordinary 404, not the gate.
    j.refused(ctx, j.moderator(ctx, "DELETE", f"/v1/admin/academic-resources/{uuid4()}"), 404, 403)


def test_the_lms_sync_runs_while_manual_uploads_are_closed(db, start_api, monkeypatch) -> None:
    """The production defaults together: sync on, uploads off, and the library still fills from the LMS."""

    from qdrant_client.common import client_warnings

    # The in-memory client warns once per process; keep that once to this test
    # so a later test that expects the warning still sees it.
    monkeypatch.setattr(client_warnings, "SEEN_MESSAGES", set())

    api = start_api("native+library", ledger=False, env={
        **CLOSED, "RAVEN_LMS_SYNC_ENABLED": "true",
    })
    ctx = _closed_context(api)
    j.submit_document(ctx)  # still 503

    # The bridge's change notice is accepted and queues one sync job.
    notice = {"doctype": "Course Lesson", "name": "l1", "event": "update", "modified": "2026-10-13T09:00:00Z"}
    assert j.ok(api.call("POST", "/v1/admin/lms-sync/notify", purpose=j.LIB_ADMIN, owner=h.LMS_SYNC_PRINCIPAL,
                         json_body=notice), 202) == {"accepted": True}
    factory = api.app.state.raven_chat_session_factory
    with factory() as session:
        queued = session.execute(text(
            "SELECT state, lms_sync_targets FROM rag_library_jobs WHERE kind = 'lms_sync' AND state = 'pending'"
        )).mappings().all()
    assert len(queued) == 1 and queued[0]['state'] == 'pending'
    assert LmsSyncTargets.from_json(queued[0]['lms_sync_targets']) == LmsSyncTargets(lessons=frozenset({'l1'}))
    # The requester debounces a notice; play the debounce window passing.
    with factory.begin() as session:
        session.execute(text("UPDATE rag_library_jobs SET available_at = :now WHERE kind = 'lms_sync'"),
                        {"now": utc_now()})

    # The worker's sync, built by the real composition root from the same
    # environment the API runs with (the manual-upload switch included).
    originals = api.app.state.rag_library_runtime.original_store
    lms = FakeLms()
    built = build_lms_sync(session_factory=factory, originals=originals, reader_factory=lambda: lms)
    assert built is not None
    service, interval = built
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        client = QdrantClient(":memory:")
        dense, hybrid = _MemoryDenseStore(client=client), _MemoryHybridStore(client=client)
        dense.provision()
        hybrid.provision()
    try:
        pipeline = LibraryIndexPipeline(
            originals=originals, qdrant=dense, embedder=_HashEmbedder(), hybrid_qdrant=hybrid,
            hybrid_embedder=_HybridEmbedder(),
        )
        worker = LibraryWorker(
            session_factory=factory, pipeline=pipeline, originals=originals, qdrant=dense, hybrid_qdrant=hybrid,
            lease_seconds=120, lms_sync=service, lms_sync_interval_seconds=interval,
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            for _ in range(60):
                if worker.run_once().outcome == "idle":
                    break
            else:  # pragma: no cover - a hang is the failure
                raise AssertionError("the LMS sync worker did not become idle")
    finally:
        client.close()

    assert ("catalogue", COURSE) in lms.reads
    with factory() as session:
        synced = session.scalars(select(RagLibraryResource).where(RagLibraryResource.lms_source_key.is_not(None))).all()
        jobs = session.execute(text(
            "SELECT state, lms_sync_targets FROM rag_library_jobs WHERE kind = 'lms_sync'"
        )).mappings().all()
    # The first due periodic check widens the targeted notice's pending job
    # before claim, so this one full sync includes both lessons and the file.
    assert {row.lms_source_key for row in synced} == {"Course Lesson:l1:body", "Course Lesson:l2:body", "File:F-1"}
    for row in synced:
        assert row.scope == "public" and row.publication_state == "published"
        assert row.course_ref == canonical_lms_course_ref(COURSE)
        assert row.created_by_user_id == LMS_SYNC_APPROVER and row.active_version_id is not None
    # Exactly one completed full reconciliation; no pending or duplicate job.
    assert [dict(job) for job in jobs] == [{'state': 'completed', 'lms_sync_targets': None}]
    # The fallback is still closed after the sync filled the library.
    j.admin_submit_resource(ctx)
