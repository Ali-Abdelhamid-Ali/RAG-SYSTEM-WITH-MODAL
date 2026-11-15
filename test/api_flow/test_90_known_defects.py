"""Product defects this harness found, each pinned by its correct behaviour.

api-flow-marker: p15-test-known-defects-v1

Every test asserts what the contract promises.  An open defect is
``xfail(strict=True)``: it fails for the stated reason today, and the day the
defect is fixed it XPASSes, which fails the run, so the marker (and the
matching ``KNOWN_DEFECTS`` entry in ``_journey.py``) must be removed in the
same change.  A test with no marker pins a defect that has been fixed; it
stays as the regression guard for that contract.
"""
from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from scr.shared.service_auth import ServicePurpose

from . import _harness as h
from . import _journey as j
from . import _schema as s
from ._retirement_admission import install_admission


def _defect(defect_id: str):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"{defect_id}: {j.KNOWN_DEFECTS[defect_id]}")


_SOURCE_ROUTES = ("/v1/raven/jobs", "/v1/raven/jobs/status", "/v1/raven/jobs/citations", "/v1/raven/jobs/cancel-uncertain")


def _source_body(path: str, owner: str, channel: str, message_id: str) -> dict:
    body = j.status_body(owner, channel, message_id)
    return {**body, "question": j.QUESTION_A} if path == "/v1/raven/jobs" else body


@pytest.mark.parametrize("path", _SOURCE_ROUTES)
def test_another_students_source_is_the_same_404_as_an_absent_one_not_500(start_api, path, monkeypatch, tmp_path):
    """Fixed NATIVE_DENIAL_500: ``RavenNativeSourceDenied`` from
    ``resolve_question`` escaped acceptance, /status, /citations and
    /cancel-uncertain as 500.  It is now the 404 an absent source gets, with
    the identical body, so the response is no existence oracle for A's
    channel or message."""

    api = start_api("native")
    if path == "/v1/raven/jobs":
        install_admission(api, monkeypatch=monkeypatch, tmp_path=tmp_path)
        api.app.state.retirement_http_configured = True
    api.world.bridge.add_channel(j.CHANNEL_A, owner=h.STUDENT_A)
    message = api.world.bridge.post(j.CHANNEL_A, j.QUESTION_A)

    def ask(message_id: str):
        return api.call("POST", path, purpose=ServicePurpose.JOBS, owner=h.STUDENT_B, channel=j.CHANNEL_A,
                        json_body=_source_body(path, h.STUDENT_B, j.CHANNEL_A, message_id))

    denied, absent = ask(message.message_id), ask("msg-that-never-existed")
    assert denied.status_code == absent.status_code == 404
    assert {key: value for key, value in denied.json().items() if key != "request_id"} == \
        {key: value for key, value in absent.json().items() if key != "request_id"}
    assert denied.json()["detail"] == "not_found"
    for value in (h.STUDENT_A, h.STUDENT_B, j.QUESTION_A, message.message_id, j.CHANNEL_A):
        assert value not in denied.text


@pytest.mark.parametrize("path", _SOURCE_ROUTES)
def test_a_bridge_outage_is_503_with_retry_after_not_500(start_api, path, monkeypatch, tmp_path):
    """Fixed NATIVE_DENIAL_500: ``RavenNativeSourceUnavailable`` escaped the
    same four routes as 500.  An outage is retryable, never an absence."""

    api = start_api("native")
    if path == "/v1/raven/jobs":
        install_admission(api, monkeypatch=monkeypatch, tmp_path=tmp_path)
        api.app.state.retirement_http_configured = True
    api.world.bridge.add_channel(j.CHANNEL_A, owner=h.STUDENT_A)
    message = api.world.bridge.post(j.CHANNEL_A, j.QUESTION_A)
    api.world.bridge.unavailable = True
    response = api.call("POST", path, purpose=ServicePurpose.JOBS, owner=h.STUDENT_A, channel=j.CHANNEL_A,
                        json_body=_source_body(path, h.STUDENT_A, j.CHANNEL_A, message.message_id))
    assert response.status_code == 503 and int(response.headers["retry-after"]) >= 1
    assert response.json()["detail"] == "native_source_unavailable"
    assert j.QUESTION_A not in response.text and h.STUDENT_A not in response.text


def test_a_full_student_queue_is_503_job_queue_full_not_500(db, start_api, api_flow_world, tmp_path):
    """The opt-in compatibility jobs route reports a full native owner queue."""
    frappe = api_flow_world.frappe
    frappe.add_user(h.STUDENT_A)
    channel = frappe.dm(h.STUDENT_A)
    questions = (j.QUESTION_A, "And what about diuretic dosing?")
    messages = [frappe.post(channel, h.STUDENT_A, question) for question in questions]
    originals = tmp_path / "originals"
    originals.mkdir()
    env = {**h.rest_mode_environment(api_flow_world, tmp_path),
           "RAVEN_LIBRARY_ORIGINAL_ROOT": str(originals),
           "LEGACY_BRIDGE_ROUTES_ENABLED": "true", "RAVEN_JOB_OWNER_QUEUE_LIMIT": "1"}
    api = start_api("native", workers=False, env=env)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    responses = []
    for message_id, question in zip(messages, questions, strict=True):
        payload = j.job_body(ctx, owner=h.STUDENT_A, channel=channel, message_id=message_id,
                             question=question, selection=False)
        responses.append(j.jobs(ctx, "/v1/raven/jobs", payload, owner=h.STUDENT_A, channel=channel))
    assert responses[0].status_code == 202, responses[0].text
    response = responses[1]
    assert response.status_code == 503
    assert response.json() == {"error": "service_unavailable", "detail": "job_queue_full",
                               "request_id": response.headers["x-request-id"]}
    assert response.headers["retry-after"] == "1"
    assert j.QUESTION_A not in response.text and h.STUDENT_A not in response.text


def test_a_citation_from_an_unpaginated_source_keeps_the_key_set_the_bridge_accepts(db, start_api, api_flow_world, tmp_path):
    """Fixed CITATION_PAGE_KEY_DROPPED: ``response_model_exclude_none=True`` on
    /v1/raven/jobs/citations and /citations/reply dropped the nullable
    ``page_number_zero_based``; the bridge (events.py ``library_citations``)
    accepts only key sets containing a page key and rejects the whole
    citation response otherwise.  The API now always emits it (null when
    unpaginated)."""

    from .test_40_fail_closed import _rest_world

    ctx = _rest_world(start_api, api_flow_world, tmp_path, workers=True)
    api = ctx.api
    j.submit_document(ctx)
    api.settle()
    # Only cited sources are displayed (M5.8); cite every sent source so the
    # unpaginated private notes are displayed whatever rank they retrieve at.
    ctx.gateway.script.cite = "all"
    try:
        j.ask_question(ctx)
    finally:
        ctx.gateway.script.cite = "first"
    result = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations", j.status_body(h.STUDENT_A, ctx.channel_a, ctx.ids["q_a"]),
                         owner=h.STUDENT_A, channel=ctx.channel_a))
    assert result["citations"] and all(set(item) in j.BRIDGE_CITATION_KEY_SETS for item in result["citations"])
    unpaginated = [item for item in result["citations"] if item["title"] == "My cardiology notes"]
    assert unpaginated and all(item["page_number_zero_based"] is None for item in unpaginated)
    reply = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations/reply", j.reply_body(h.STUDENT_A, ctx.channel_a, ctx.ids["reply_a"]),
                        owner=h.STUDENT_A, channel=ctx.channel_a))
    assert reply["citations"] and all(set(item) in j.BRIDGE_CITATION_KEY_SETS for item in reply["citations"])


def test_cancelling_a_question_that_has_no_job_is_404(db, start_api):
    """Fixed CANCEL_MISSING_JOB_409: ``mounted_cancel_uncertain_job`` mapped
    "no such job" and "job not uncertain" to the same 409."""

    api = start_api("native", workers=False)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    response = j.jobs(ctx, "/v1/raven/jobs/cancel-uncertain", j.status_body(h.STUDENT_A, j.CHANNEL_A, ctx.ids["q_a"]),
                      owner=h.STUDENT_A, channel=j.CHANNEL_A)
    assert response.status_code == 404 and response.json()["detail"] == "not_found"


@pytest.mark.parametrize("label", h.RUNTIME_LABELS)
def test_the_removed_analytics_and_training_operations_answer_404_in_every_runtime(start_api, label):
    """M8.2 (2026-10-12): the administrator analytics report and the five
    training-draft operations were removed with ``model_runs``,
    ``chat_events`` and ``training_examples`` (the owner's decision: only
    product data stays in the database; tracing goes to LangSmith).  This
    replaces the guards that pinned NATIVE_TRAINING_UNCONFIGURED and
    LEGACY_TRAINING_DRAFT_500: neither route exists any more, a correctly
    signed administrator call is an absent route, and the training-pair
    resolver is no longer installed."""

    api = start_api(label, workers=False)
    schema = api.call("GET", "/openapi.json").json()
    assert not [path for path in schema["paths"] if path.startswith(("/v1/admin/analytics", "/v1/admin/training"))]
    assert not {"admin-analytics", "admin-training"} & {tag["name"] for tag in schema["tags"]}
    for method, path in (
        ("POST", "/v1/admin/analytics/report"), ("POST", "/v1/admin/training/drafts"),
        ("POST", "/v1/admin/training/list"), ("POST", "/v1/admin/training/export"),
        ("PATCH", f"/v1/admin/training/{uuid4()}"), ("POST", f"/v1/admin/training/{uuid4()}/review"),
    ):
        response = api.call(method, path, purpose=ServicePurpose.ADMIN, json_body={})
        assert response.status_code == 404, (method, path, response.status_code)
    assert getattr(api.app.state, "raven_native_training_pair_provider", None) is None


def test_no_runtime_can_reach_the_retired_projection_schema(db, start_api, api_flow_world, tmp_path):
    """Fixed LEGACY_RETIRED_SCHEMA_500 (defect 6): the legacy (non-native)
    runtime answered 500 on the chat routes once ``chats``/``messages`` were
    retired (alembic 20261002), because it read that projection.  The legacy
    mode was retired as a whole on 2026-10-06: no profile can select it, a
    ``RAVEN_NATIVE_PERSISTENCE_ENABLED=false`` environment is refused at
    startup (``test_40_fail_closed``), and a runtime without the native reader
    answers the canonical 503 instead of reading the projection.  This stays
    as the regression guard: the chat header route, under the migrated head,
    is served natively and never 500, and with the native reader withdrawn it
    is the 503 that defect 6 should always have been."""

    frappe = api_flow_world.frappe
    frappe.add_user(h.STUDENT_A, roles=("Student", "LMS Student"))
    channel = frappe.dm(h.STUDENT_A)
    frappe.post(channel, h.STUDENT_A, j.QUESTION_A)
    originals = tmp_path / "originals"
    originals.mkdir()
    env = {**h.rest_mode_environment(api_flow_world, tmp_path), "RAVEN_LIBRARY_ORIGINAL_ROOT": str(originals)}
    api = start_api("native", workers=False, env=env)
    path = f"/v1/chats/{api.chat_id(channel)}"
    served = api.call("GET", path, purpose=ServicePurpose.CHAT_METADATA, owner=h.STUDENT_A, channel=channel)
    assert served.status_code == 200 and served.json()["source"] == "native", served.text[:200]
    api.app.state.raven_native_read_enabled = False
    response = api.call("GET", path, purpose=ServicePurpose.CHAT_METADATA, owner=h.STUDENT_A, channel=channel)
    assert response.status_code == 503
    assert response.json() == {"error": "service_unavailable", "detail": "native_read_not_configured",
                               "request_id": response.headers["x-request-id"]}


def test_the_private_file_list_reports_the_uploaded_size(db, start_api, api_flow_world, tmp_path):
    """Fixed MY_FILES_SIZE_NULL: ``LibraryPrivateResourceItem.original_size_bytes``
    was never populated, so ``GET /v1/data/my-files`` always answered
    ``source_size_bytes: null``.  ``LibraryApiService`` now reads the size of
    the retained original the listing names (stat only, no content read)."""

    from .test_80_raven_rest_inbox import LMS_COURSE, LMS_REF, _seed_lms_course

    for owner in (h.STUDENT_A, h.STUDENT_B):
        api_flow_world.frappe.add_user(owner, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
    api_flow_world.frappe.add_user(h.OUTSIDER, roles=("Student", "LMS Student"))
    api = start_api("native+library", workers=True, env=h.rest_mode_environment(api_flow_world, tmp_path))
    _seed_lms_course(api)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.submit_document(ctx, course_ref=LMS_REF)
    api.settle()
    page = j.ok(api.call("GET", "/v1/data/my-files", purpose=ServicePurpose.LIBRARY, owner=h.STUDENT_A,
                         params={"course_ref": LMS_REF}))
    mine = next(item for item in page["items"] if item["file_id"] == ctx.ids["a_file"])
    assert mine["source_size_bytes"] == len(j.PRIVATE_A_TEXT.encode())


def test_a_published_stream_event_keeps_its_own_type():
    """Fixed STREAM_EVENT_TYPE_OVERWRITTEN: ``local snapshot = event`` aliased
    one Lua table, so ``snapshot['type'] = 'snapshot'`` rewrote the event
    before XADD and the relay never saw ``committed``.  Reproduced on a real
    Redis 7 before the fix; the disposable-Redis regression is
    ``test_redis_stream_records_keep_their_own_type_and_fragment_text``.
    ``_fakes.FakeRedis`` follows whichever snapshot construction the script
    uses, so this test fails again if the aliasing returns."""

    from scr.integrations.streaming.contracts import RavenStreamEvent, RavenStreamSettings
    from scr.integrations.streaming.event_store import RedisRavenStreamEventStore

    from . import _fakes

    settings = RavenStreamSettings(enabled=True, redis_url="redis://stream-defect.api-flow.test/0",
                                   service_token="s" * 32, site=h.SITE)
    store = RedisRavenStreamEventStore.__new__(RedisRavenStreamEventStore)
    store._settings = settings
    store._client = _fakes.fake_redis_from_url(settings.redis_url)
    event = RavenStreamEvent(type="delta", seq=0, job_id=uuid4(), site=h.SITE, owner_user_id=h.STUDENT_A,
                             channel_id=j.CHANNEL_A, question_message_id="m-1", question_digest="a" * 64,
                             text="partial", state="generating")
    published = asyncio.run(store.publish(event))
    assert published.type == "delta" and published.text == "partial"


@pytest.mark.parametrize("label", h.RUNTIME_LABELS)
def test_every_rendered_operation_belongs_to_a_walk_through_group(start_api, label):
    """Fixed UNGROUPED_OPERATION: POST /v1/admin/identity-retirements (tag
    ``admin-identity``) was in neither ``_OPENAPI_TAG_GROUPS`` nor
    ``OPENAPI_TAGS``, so the Swagger walk-through skipped it.  It is now group
    9, last, because it deletes a student's data."""

    api = start_api(label)
    schema = api.call("GET", "/openapi.json").json()
    assert s.ungrouped(schema) == []
    used = {tag for item in schema["paths"].values() for operation in item.values() for tag in operation.get("tags", [])}
    assert used <= {tag["name"] for tag in schema["tags"]}
    assert ("POST", "/v1/admin/identity-retirements") in [step.op for step in s.journey(schema)]


@pytest.mark.parametrize("label", h.RUNTIME_LABELS)
def test_no_runtime_renders_the_retired_local_development_operations(start_api, label):
    """Fixed LOCAL_WALKTHROUGH_ORDER: the local walk-through needed its cookie
    session (step 0b) before the chat steps that used it.  The local-anonymous
    chat was retired on 2026-10-06, so the guard is now that none of its
    operations, tags or walk-through groups render in any profile."""

    api = start_api(label)
    schema = api.call("GET", "/openapi.json").json()
    operations = set(s.operations(schema))
    s.assert_scan_matched_something(operations, minimum=37)
    assert not {
        ("POST", "/v1/local/session"), ("POST", "/v1/chats"), ("POST", "/v1/chats/{chat_id}/messages"),
        ("GET", "/v1/analytics/summary"),
    } & operations
    assert not {"chat-session", "chat-analytics"} & {tag["name"] for tag in schema["tags"]}
    assert "LocalAnonymousCookie" not in schema["components"]["securitySchemes"]
    assert all("Local development" not in group["name"] for group in schema["x-tagGroups"])


def test_a_maximal_history_cursor_reaches_the_route(start_api):
    """Fixed QUERY_BOUND_MISMATCH: the route allowed ``before`` up to 2048
    characters while the signed gate refuses any query string over 2048
    (scr/shared/service_auth.py ``_validate_request_shape``).  The bound is
    read from the rendered schema, and the longest query the route accepts
    -- the maximal cursor *and* the maximal limit -- must reach the route."""

    api = start_api("native")
    schema = api.call("GET", "/openapi.json").json()
    parameters = schema["paths"]["/v1/chats/{chat_id}/messages"]["get"]["parameters"]
    before = next(item for item in parameters if item["name"] == "before")
    bound = next(option["maxLength"] for option in before["schema"]["anyOf"] if "maxLength" in option)
    limit = next(item for item in parameters if item["name"] == "limit")["schema"]["maximum"]
    response = api.call("GET", f"/v1/chats/{api.chat_id(j.CHANNEL_A)}/messages", purpose=ServicePurpose.CHAT_METADATA,
                        owner=h.STUDENT_A, channel=j.CHANNEL_A, params={"before": "A" * bound, "limit": limit})
    assert len(response.request.url.query) <= 2048
    assert response.status_code != 401, response.text


def _envelope(response, *, error: str, detail: str) -> None:
    assert response.json() == {"error": error, "detail": detail, "request_id": response.headers["x-request-id"]}


def test_every_refusal_uses_the_canonical_envelope(start_api):
    """Fixed ERROR_ENVELOPE_INCONSISTENT: only DomainError, validation and
    unhandled errors used the envelope; ``HTTPException`` and the pre-parse
    gate answered ``{"detail": ...}`` and its 413/408 an empty text body.
    Every refusal is now ``{"error", "detail", "request_id"}``, and the
    request id is the one the ``X-Request-ID`` header carries."""

    api = start_api("native")
    # Pre-parse gate: an unsigned caller and an oversized body, refused before
    # FastAPI decodes a byte of JSON.
    _envelope(api.call("POST", "/v1/raven/jobs", json_body={}, sign=False), error="unauthorized", detail="unauthorized")
    oversized = api.client.request("POST", "/v1/raven/jobs", content=b"x" * 100_000,
                                   headers={"content-type": "application/json"})
    assert oversized.status_code == 413
    _envelope(oversized, error="payload_too_large", detail="request_too_large")
    # A route's ``HTTPException`` and Starlette's own 404/405.
    _envelope(api.call("GET", "/v1/no-such-route"), error="not_found", detail="Not Found")
    _envelope(api.call("DELETE", "/v1/health/live"), error="method_not_allowed", detail="Method Not Allowed")
    # Domain, validation: already canonical, still canonical.
    _envelope(api.call("GET", "/v1/health/ready"), error="dependency_unavailable", detail="RAG dependencies are not ready")


def test_a_gate_refusal_keeps_its_headers_and_echoes_nothing(start_api):
    """The envelope adds a body; it removes no header and repeats no input."""

    api = start_api("native")
    probe = "/v1/raven/jobs?" + "student=" + h.STUDENT_A
    response = api.client.request("POST", probe, content=b"{}", headers={"content-type": "application/json"})
    assert response.status_code == 401
    assert h.STUDENT_A not in response.text and "student=" not in response.text and "/v1/raven" not in response.text
    assert response.headers["x-request-id"] == response.json()["request_id"]


def test_a_route_refusal_keeps_retry_after_inside_the_envelope(start_api):
    """``Retry-After`` set on an ``HTTPException`` survives the envelope."""

    api = start_api("native")
    api.world.bridge.add_channel(j.CHANNEL_A, owner=h.STUDENT_A)
    message = api.world.bridge.post(j.CHANNEL_A, j.QUESTION_A)
    api.world.bridge.unavailable = True
    response = api.call("POST", "/v1/raven/jobs/status", purpose=ServicePurpose.JOBS, owner=h.STUDENT_A,
                        channel=j.CHANNEL_A, json_body=j.status_body(h.STUDENT_A, j.CHANNEL_A, message.message_id))
    assert response.status_code == 503 and int(response.headers["retry-after"]) >= 1
    _envelope(response, error="service_unavailable", detail="native_source_unavailable")
