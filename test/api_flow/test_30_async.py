"""What a synchronous client cannot prove: streaming, concurrency, lock scope.

api-flow-marker: p15-test-async-v1

``anyio`` with the backend pinned to asyncio (``conftest.anyio_backend``); no
pytest-asyncio.  The application is started once through its lifespan by the
harness (``TestClient``), and these tests then drive the *same* ASGI app from
the test's own event loop: ``httpx.AsyncClient`` over ``ASGITransport`` for
HTTP, and a raw ASGI websocket session for the signed stream relay, which
``httpx`` cannot speak.
"""
from __future__ import annotations

import json
import threading
from uuid import UUID

import anyio
import httpx
import pytest
from sqlalchemy import text

from scr.shared.service_auth import ServicePurpose
from scr.stores.library.retrieval_context import apply_outside_sources_declaration

from . import _harness as h
from . import _journey as j
from .test_80_raven_rest_inbox import LMS_CHAPTER_ALIAS, LMS_COURSE, LMS_REF, _seed_lms_course

pytestmark = pytest.mark.anyio


def _async_client(api) -> httpx.AsyncClient:
    # ``raise_app_exceptions=False``: an unhandled error must surface as the
    # 500 response a real client would receive, not as a test-side exception.
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.asgi_app, raise_app_exceptions=False),
        base_url=f"http://{h.API_AUTHORITY}",
    )


async def _signed(client: httpx.AsyncClient, method: str, path: str, *, purpose, owner=None, channel=None,
                  payload=None, body=None, content_type="application/json") -> httpx.Response:
    raw = body if body is not None else (h.encode_json(payload) if payload is not None else b"")
    headers = h.signed_headers(purpose=purpose, method=method, path=path, body=raw, owner=owner, channel=channel,
                               content_type=content_type)
    return await client.request(method, path, content=raw, headers=headers)


class WebSocketSession:
    """A minimal ASGI websocket client, run inside the test's event loop."""

    def __init__(self, app, headers: dict[str, str]) -> None:
        self._app = app
        self._headers = [(name.lower().encode("latin-1"), value.encode("latin-1")) for name, value in headers.items()]
        self._inbound_send, self._inbound_receive = anyio.create_memory_object_stream(32)
        self.frames: list[dict] = []
        self.accepted = False
        self.closed_code: int | None = None
        self._frame_arrived = anyio.Event()

    async def _receive(self):
        return await self._inbound_receive.receive()

    async def _send(self, message) -> None:
        if message["type"] == "websocket.accept":
            self.accepted = True
        elif message["type"] == "websocket.send":
            self.frames.append(json.loads(message.get("text") or message.get("bytes")))
            self._frame_arrived.set()
            self._frame_arrived = anyio.Event()
        elif message["type"] == "websocket.close":
            self.closed_code = message.get("code", 1000)

    async def run(self, task_status=anyio.TASK_STATUS_IGNORED) -> None:
        scope = {
            "type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "ws",
            "path": "/v1/raven/stream", "raw_path": b"/v1/raven/stream", "query_string": b"", "root_path": "",
            "headers": [(b"host", h.API_AUTHORITY.encode()), *self._headers], "client": ("127.0.0.1", 40000),
            "server": (h.API_AUTHORITY, 80), "subprotocols": [], "state": {},
        }
        await self._inbound_send.send({"type": "websocket.connect"})
        task_status.started()
        await self._app(scope, self._receive, self._send)

    async def send_json(self, value: dict) -> None:
        await self._inbound_send.send({"type": "websocket.receive", "text": json.dumps(value)})

    async def disconnect(self) -> None:
        await self._inbound_send.send({"type": "websocket.disconnect", "code": 1000})

    async def wait_for(self, predicate, *, timeout: float) -> None:
        with anyio.fail_after(timeout):
            while not predicate(self.frames):
                await self._frame_arrived.wait()


def _stream_headers() -> dict[str, str]:
    return h.signed_headers(purpose=ServicePurpose.STREAM_RELAY, method="GET", path="/v1/raven/stream", body=b"",
                            content_type=None, scheme="ws")


def _capture_rest_delivery(monkeypatch):
    from scr.integrations.frappe_rest.delivery import plain_text_to_raven_html
    from scr.integrations.frappe_rest.rest_delivery import RestRavenDeliveryClient

    records = []
    original = RestRavenDeliveryClient.deliver

    async def capture(self, payload):
        expected_html = plain_text_to_raven_html(self._present(payload.reply))
        receipt = await original(self, payload)
        records.append((payload, receipt, expected_html))
        return receipt

    monkeypatch.setattr(RestRavenDeliveryClient, "deliver", capture)
    return records


def _delivered_text(api, records, job_id, message_id, channel):
    [(payload, receipt, expected_html)] = [item for item in records if str(item[0].job_id) == job_id]
    frappe = api.world.frappe
    [row] = frappe.replies(message_id)
    assert payload.owner_user_id == h.STUDENT_A and payload.channel_id == channel
    assert payload.question_message_id == message_id
    assert receipt.job_id == payload.job_id and receipt.requested_reply_message_id == str(payload.reply_message_id)
    assert row["owner"] == frappe.assistant and row["channel_id"] == channel
    assert row["linked_message"] == message_id and row["text"] == expected_html
    with api.app.state.raven_chat_session_factory() as session:
        reply_id = session.execute(text("SELECT raven_reply_message_id FROM rag_chat_jobs WHERE id = :id"),
                                   {"id": job_id}).scalar_one()
    assert row["name"] == receipt.raven_reply_message_id == reply_id
    return payload.reply


async def test_a_streamed_answer_arrives_in_order_and_the_relay_closes_cleanly(db, start_api, api_flow_world, tmp_path, monkeypatch):
    records = _capture_rest_delivery(monkeypatch)
    frappe = api_flow_world.frappe
    frappe.add_user(h.STUDENT_A)
    channel = frappe.dm(h.STUDENT_A)
    message = frappe.post(channel, h.STUDENT_A, j.QUESTION_A)
    originals = tmp_path / "originals"
    originals.mkdir()
    env = {**h.rest_mode_environment(api_flow_world, tmp_path),
           "RAVEN_LIBRARY_ORIGINAL_ROOT": str(originals), "LEGACY_BRIDGE_ROUTES_ENABLED": "true"}
    api = start_api("native", workers=True, env=env)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    async with _async_client(api) as client:
        accepted = await _signed(client, "POST", "/v1/raven/jobs", purpose=ServicePurpose.JOBS, owner=h.STUDENT_A,
                                 channel=channel, payload=j.job_body(ctx, owner=h.STUDENT_A, channel=channel,
                                                                        message_id=message, question=j.QUESTION_A,
                                                                        selection=False))
        assert accepted.status_code == 202, accepted.text
        job_id = accepted.json()["job_id"]
    await anyio.to_thread.run_sync(api.settle)
    reply = _delivered_text(api, records, job_id, message, channel)
    # The gateway SSE frames were consumed in order: the reply is exactly the
    # text the fake model streamed, chunk boundaries and all.
    streamed = [request for request in api.world.gateway.chat_requests if request.get("stream")]
    assert len(streamed) == 1, "the answer was not generated over the SSE path"
    # An uncited answer is outside_sources: the delivered text carries the
    # no-sources footer once (restored RAG behaviour, 3c2b076).
    # No selection: plain chat closes with the general-knowledge line (2026-11-05).
    # Student-modes plan 2026-11-09 (owner): no footer; the reply is the model's text.
    from scr.DB.schemas.native_library import outside_sources_declared

    assert not outside_sources_declared(reply)

    session = WebSocketSession(api.asgi_app, _stream_headers())
    async with anyio.create_task_group() as group:
        await group.start(session.run)
        await session.send_json({"version": 1, "action": "subscribe", "job_id": job_id, "after": 0})
        try:
            await session.wait_for(lambda frames: any(f.get("state") == "delivered" for f in frames), timeout=10)
        except TimeoutError as timeout:
            seen = [(f.get("type"), f.get("state"), f.get("seq")) for f in session.frames]
            raise AssertionError(f"no delivered frame; frames={seen}") from timeout
        assert session.accepted
        await session.disconnect()
    # The endpoint returned on its own after the disconnect (the task group
    # would otherwise hang), and it sent nothing after the terminal frame.
    frames = [frame for frame in session.frames if frame.get("job_id") == job_id]
    assert frames and len(frames) == len(session.frames), "a frame for another job reached this subscription"
    sequence = [frame["seq"] for frame in frames]
    assert sequence == sorted(sequence) and len(set(sequence)) == len(sequence), sequence
    for frame in frames:
        assert frame["owner_user_id"] == h.STUDENT_A and frame["channel_id"] == channel and frame["site"] == h.SITE
    states = [frame.get("state") for frame in frames]
    lifecycle = {"pending": 0, "generating": 1, "generated": 2, "answered": 2, "delivered": 3}
    assert all(state in lifecycle for state in states), states
    ranks = [lifecycle[state] for state in states]
    assert ranks == sorted(ranks) and states[-1] == "delivered", f"the stream went backwards: {states}"
    # Every record keeps its own type: the acceptance preview is the one
    # ``snapshot``, then the model run, ending on the bridge-terminal
    # ``committed`` the relay needs to close a subscription.
    types = [frame["type"] for frame in frames]
    assert types[0] == "snapshot" and "snapshot" not in types[1:], types
    assert "started" in types and "delta" in types and types[-1] == "committed", types
    assert types.index("started") < types.index("delta") < types.index("generation_finished"), types
    # Fold the frames the way the Raven client reducer does (patch 0002):
    # a delta *appends* its own fragment, generation_finished carries the
    # whole text.  A delta carrying cumulative text would double the preview.
    preview, previews = "", []
    for frame in frames:
        if frame["type"] in {"snapshot", "started"}:
            preview = frame.get("text") or ""
        elif frame["type"] == "delta":
            preview += frame.get("text") or ""
        elif frame["type"] == "generation_finished":
            preview = frame.get("text") or preview
        previews.append(preview)
    fragments = "".join(frame.get("text") or "" for frame in frames if frame["type"] == "delta")
    # The no-sources footer is appended once after generation, so the deltas
    # carry the model text and the delivered reply adds only that footer.
    # Student-modes plan 2026-11-09: no footer is appended, so the deltas are the reply.
    assert fragments == reply, "the delta fragments do not concatenate to the delivered answer"
    assert previews[-1] == reply, "the streamed preview does not converge on the delivered answer"
    # The client-visible preview only ever grows by appending.
    assert all(later.startswith(earlier) for earlier, later in zip(previews, previews[1:], strict=False))


async def test_an_outside_sources_answer_streams_the_model_text_then_finishes_on_the_declared_text(db, start_api, api_flow_world, tmp_path, monkeypatch):
    """M5.3 (ق-ت) over the real stream: the declaration arrives only with ``generation_finished``.

    Since the restored RAG behaviour (3c2b076) the declaration is the closing
    no-sources footer, not an opening line; everything below holds for it.

    The service, not the model, declares an answer that displays no citation,
    and it decides that only after the whole answer is in.  So the deltas carry
    the model's own text, and the terminal ``generation_finished`` frame
    replaces the preview with the declared, delivered text.  The append-only
    preview of a plain answer (above) therefore does not hold for this answer,
    by design: the last frame is a replacement, which the Raven client reducer
    (patch 0002) already applies, since ``generation_finished`` carries the
    whole text.
    """
    from scr.DB.schemas.native_library import OUTSIDE_SOURCES_FOOTERS, outside_sources_declared

    footer = j.outside_sources_footer("en")
    from .test_50_answer_quality import _library_rest

    records = _capture_rest_delivery(monkeypatch)
    ctx = _library_rest(start_api, api_flow_world, tmp_path)
    api = ctx.api
    frappe = api_flow_world.frappe
    channel = frappe.dm(h.STUDENT_A)

    ctx.gateway.script.cite = "none"
    try:
        message = frappe.post(channel, h.STUDENT_A, j.QUESTION_A)
        async with _async_client(api) as client:
            payload = j.job_body(ctx, owner=h.STUDENT_A, channel=channel, message_id=message,
                                 question=j.QUESTION_A, selection=True)
            payload["library_selection"].update(course_ref=LMS_REF, chapter_refs=[LMS_CHAPTER_ALIAS])
            accepted = await _signed(
                client, "POST", "/v1/raven/jobs", purpose=ServicePurpose.JOBS, owner=h.STUDENT_A, channel=channel,
                payload=payload,
            )
            assert accepted.status_code == 202, accepted.text
            job_id = accepted.json()["job_id"]
        await anyio.to_thread.run_sync(api.settle)
    finally:
        ctx.gateway.script.cite = "first"
    reply = _delivered_text(api, records, job_id, message, channel)
    assert not reply.endswith(footer) and not outside_sources_declared(reply), reply[-160:]

    session = WebSocketSession(api.asgi_app, _stream_headers())
    async with anyio.create_task_group() as group:
        await group.start(session.run)
        await session.send_json({"version": 1, "action": "subscribe", "job_id": job_id, "after": 0})
        try:
            await session.wait_for(lambda frames: any(f.get("state") == "delivered" for f in frames), timeout=10)
        except TimeoutError as timeout:
            seen = [(f.get("type"), f.get("state"), f.get("seq")) for f in session.frames]
            raise AssertionError(f"no delivered frame; frames={seen}") from timeout
        await session.disconnect()
    frames = [frame for frame in session.frames if frame.get("job_id") == job_id]
    types = [frame["type"] for frame in frames]
    assert types[-1] == "committed", types
    deltas = [frame.get("text") or "" for frame in frames if frame["type"] == "delta"]
    model_text = "".join(deltas)
    # No delta carries the declaration, in either language: it is the
    # service's, added after the model finished.
    assert not any(text in model_text for text in OUTSIDE_SOURCES_FOOTERS.values()), model_text[-160:]
    [finished] = [frame for frame in frames if frame["type"] == "generation_finished"]
    assert finished.get("answer_outcome") == "outside_sources", finished
    assert finished["text"] == reply
    assert not reply.endswith(footer)  # no fixed footer (2026-11-09)
    # Citation/literal validation may withhold all speculative model deltas.
    if model_text:
        assert reply == apply_outside_sources_declaration(model_text, language="en")
    # Fold the frames like the client reducer: the preview converges on the
    # delivered text, and the one non-append step is that final replacement.
    preview, previews = "", []
    for frame in frames:
        if frame["type"] in {"snapshot", "started"}:
            preview = frame.get("text") or ""
        elif frame["type"] == "delta":
            preview += frame.get("text") or ""
        elif frame["type"] == "generation_finished":
            preview = frame.get("text") or preview
        previews.append(preview)
    assert previews[-1] == reply
    finished_index = types.index("generation_finished")
    before_finish = previews[:finished_index]
    assert all(later.startswith(earlier) for earlier, later in zip(before_finish, before_finish[1:], strict=False))
    assert previews[finished_index - 1] == model_text
    assert previews[finished_index] == reply


async def test_an_unsigned_or_wrong_purpose_stream_handshake_is_closed_without_accept(db, start_api):
    api = start_api("native", workers=False)
    for headers in ({}, h.signed_headers(purpose=ServicePurpose.JOBS, method="GET", path="/v1/raven/stream", body=b"",
                                         owner=h.STUDENT_A, channel=j.CHANNEL_A, content_type=None, scheme="ws")):
        session = WebSocketSession(api.asgi_app, headers)
        with anyio.fail_after(5):
            async with anyio.create_task_group() as group:
                await group.start(session.run)
        assert session.accepted is False and session.closed_code == 1008 and session.frames == []


async def test_concurrent_acceptance_of_one_question_creates_one_job(db, start_api, api_flow_world, tmp_path):
    frappe = api_flow_world.frappe
    frappe.add_user(h.STUDENT_A)
    channel = frappe.dm(h.STUDENT_A)
    message = frappe.post(channel, h.STUDENT_A, j.QUESTION_A)
    originals = tmp_path / "originals"
    originals.mkdir()
    env = {**h.rest_mode_environment(api_flow_world, tmp_path),
           "RAVEN_LIBRARY_ORIGINAL_ROOT": str(originals), "LEGACY_BRIDGE_ROUTES_ENABLED": "true"}
    api = start_api("native", workers=False, env=env)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    payload = j.job_body(ctx, owner=h.STUDENT_A, channel=channel, message_id=message, question=j.QUESTION_A,
                         selection=False)
    responses: list[httpx.Response] = []
    async with _async_client(api) as client:
        async def accept() -> None:
            responses.append(await _signed(client, "POST", "/v1/raven/jobs", purpose=ServicePurpose.JOBS,
                                           owner=h.STUDENT_A, channel=channel, payload=payload))

        async with anyio.create_task_group() as group:
            for _ in range(4):
                group.start_soon(accept)
    statuses = [response.status_code for response in responses]
    # Contract: identical concurrent submissions coalesce -- every racer gets
    # the one durable job (202).  Acceptance takes its quota locks with a
    # zero wait, so a racer that finds them held backs off briefly and then
    # reaches the idempotent replay path; it never sees a 500, and a 503
    # would only be the documented job_queue_full with Retry-After.
    assert 500 not in statuses, statuses
    for response in responses:
        if response.status_code == 503:
            assert response.json() == j.envelope_of(response, error="service_unavailable", detail="job_queue_full")
            assert response.headers["retry-after"] == "1"
    assert statuses == [202] * 4, statuses
    assert len({response.json()["job_id"] for response in responses}) == 1
    with api.app.state.raven_chat_session_factory() as session:
        rows = session.execute(text(
            "SELECT COUNT(*) FROM rag_chat_jobs WHERE kind = 'answer' AND question_message_id = :m"
        ), {"m": message}).scalar_one()
    assert rows == 1


async def test_concurrent_memory_approvals_of_one_message_store_one_fact(db, start_api, api_flow_world, tmp_path):
    frappe = api_flow_world.frappe
    frappe.add_user(h.STUDENT_A)
    channel = frappe.dm(h.STUDENT_A)
    message = frappe.post(channel, h.STUDENT_A, j.QUESTION_A)
    originals = tmp_path / "originals"
    originals.mkdir()
    env = {**h.rest_mode_environment(api_flow_world, tmp_path), "RAVEN_LIBRARY_ORIGINAL_ROOT": str(originals)}
    api = start_api("native", workers=False, env=env)
    path = f"/v1/chats/{api.chat_id(channel)}/memory/facts"
    body = {"source": "native", "native_source_message_id": message, "kind": "preference"}
    responses: list[httpx.Response] = []
    async with _async_client(api) as client:
        async def approve() -> None:
            responses.append(await _signed(client, "POST", path, purpose=ServicePurpose.CHAT_METADATA,
                                           owner=h.STUDENT_A, channel=channel, payload=body))

        async with anyio.create_task_group() as group:
            for _ in range(3):
                group.start_soon(approve)
        statuses = sorted(response.status_code for response in responses)
        assert 500 not in statuses and statuses.count(200) >= 1, [r.text for r in responses]
        listed = await _signed(client, "GET", path, purpose=ServicePurpose.CHAT_METADATA, owner=h.STUDENT_A,
                               channel=channel)
    facts = listed.json()["facts"]
    assert len(facts) == 1, facts
    assert {r.json()["fact_id"] for r in responses if r.status_code == 200} == {facts[0]["fact_id"]}


async def test_concurrent_uploads_under_one_idempotency_key_stage_one_version(db, start_api, api_flow_world, tmp_path):
    api_flow_world.frappe.add_user(h.STUDENT_A, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
    api = start_api("native+library", workers=False, env=h.rest_mode_environment(api_flow_world, tmp_path))
    _seed_lms_course(api)
    fields = {"course_ref": LMS_REF, "title": "Notes", "idempotency_key": j.key("concurrent")}
    body, content_type = j.multipart(fields, filename="notes.txt", content=j.PRIVATE_A_TEXT.encode(), media_type="text/plain")
    responses: list[httpx.Response] = []
    async with _async_client(api) as client:
        async def upload() -> None:
            responses.append(await _signed(client, "POST", "/v1/data/documents", purpose=ServicePurpose.LIBRARY,
                                           owner=h.STUDENT_A, body=body, content_type=content_type))

        async with anyio.create_task_group() as group:
            for _ in range(3):
                group.start_soon(upload)
    statuses = [response.status_code for response in responses]
    assert 500 not in statuses, [r.text for r in responses]
    accepted = [response.json() for response in responses if response.status_code == 202]
    assert accepted and len({item["version_id"] for item in accepted}) == 1, accepted
    with api.app.state.raven_chat_session_factory() as session:
        versions = session.execute(text("SELECT COUNT(*) FROM rag_library_versions")).scalar_one()
        resources = session.execute(text("SELECT COUNT(*) FROM rag_library_resources")).scalar_one()
    assert (resources, versions) == (1, 1)


async def test_an_upload_holds_no_row_lock_while_its_bytes_are_written(db, start_api, monkeypatch, api_flow_world, tmp_path):
    """Phase 2 of ``stage_file`` writes the original with no transaction open.

    The original store's write is paused mid-upload; while it is paused a
    second connection takes ``SELECT ... FOR UPDATE NOWAIT`` on the very
    resource row the upload created.  ``NOWAIT`` fails at once if any lock is
    held, so success proves the write is outside every transaction.
    """

    api_flow_world.frappe.add_user(h.STUDENT_A, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
    api = start_api("native+library", workers=False, env=h.rest_mode_environment(api_flow_world, tmp_path))
    _seed_lms_course(api)
    store = api.app.state.rag_library_runtime.original_store
    writing = threading.Event()
    release = threading.Event()
    seen: dict[str, UUID] = {}
    original_write = store.write_private_original

    def paused_write(*, resource_id, version_id, filename, content):
        seen["resource_id"] = resource_id
        writing.set()
        assert release.wait(10), "the lock probe never released the paused write"
        return original_write(resource_id=resource_id, version_id=version_id, filename=filename, content=content)

    # The store is a frozen-slots object owned by the runtime; patch its class
    # binding for this one instance's type, restored by monkeypatch.
    monkeypatch.setattr(type(store), "write_private_original", lambda self, **kw: paused_write(**kw))
    fields = {"course_ref": LMS_REF, "title": "Big notes", "idempotency_key": j.key("locks")}
    body, content_type = j.multipart(fields, filename="big.txt", content=b"Atrial fibrillation notes. " * 2000,
                                     media_type="text/plain")
    result: dict[str, httpx.Response] = {}

    def probe_lock() -> str:
        assert writing.wait(10), "the upload never reached its original write"
        with db.connect() as connection:
            transaction = connection.begin()
            try:
                connection.execute(text("SET SESSION innodb_lock_wait_timeout = 1"))
                row = connection.execute(
                    text("SELECT id FROM rag_library_resources WHERE id = :id FOR UPDATE NOWAIT"),
                    {"id": seen["resource_id"]},
                ).first()
                return "unlocked" if row is not None else "missing"
            except Exception as error:  # noqa: BLE001 - any NOWAIT refusal means a lock was held
                return f"locked:{type(error).__name__}"
            finally:
                transaction.rollback()
                release.set()

    async with _async_client(api) as client:
        async def upload() -> None:
            result["response"] = await _signed(client, "POST", "/v1/data/documents", purpose=ServicePurpose.LIBRARY,
                                               owner=h.STUDENT_A, body=body, content_type=content_type)

        async with anyio.create_task_group() as group:
            group.start_soon(upload)
            outcome = await anyio.to_thread.run_sync(probe_lock)
    assert outcome == "unlocked", f"the resource row was locked during the original write ({outcome})"
    assert result["response"].status_code == 202, result["response"].text
