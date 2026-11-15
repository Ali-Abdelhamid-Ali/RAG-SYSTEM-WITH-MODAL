"""Native lesson access at real HTTP, retrieval, persistence and callback seams (offline)."""
from __future__ import annotations

from test.scr.integrations.test_raven_job_service import _admitted_barrier

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.schemas.native_library import NativeAnswerDecision
from scr.integrations.library_access import (
    LibraryIdentityDenied, LibraryIdentityUnavailable, RavenLibraryIdentityClient,
    RavenLibraryIdentitySettings, LIBRARY_IDENTITY_METHOD_PATH,
)
from scr.integrations.raven_job_contract import RavenDeliveryCallback, RavenDeliveryError
from scr.integrations.raven_job_service import (
    _NativeLibraryActorResolver, _native_answer_decision, RavenJobDispatcher, RavenJobRuntimeSettings,
)
from scr.shared.lms_access import LMS_ACCESS_CONTRACT, LmsSourceLessons, lms_groups_payload
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose
from scr.stores.library.contracts import LibraryAccessDenied, LibraryActor, SearchLease, canonical_lms_course_ref
from scr.stores.library.management import LibrarySearchCandidate, _native_lms_resource_ids
from scr.stores.library.hybrid_qdrant import HYBRID_STUDENT_COLLECTION, HYBRID_UNIVERSITY_COLLECTION, HybridFusedSearchHit
from scr.stores.library.retrieval_context import (
    AuthorizedLibraryRetrievalService, BoundedRetrievalPostProcessor, LibrarySelection,
    LibraryRetrievalUnavailable, LibrarySource, RetrievalPostProcessingPolicy,
    SOURCE_GROUNDED_PROMPT_VERSION, build_source_grounded_prompt,
)

OWNER = "student@example.invalid"
COURSE = "Native course / العربية"
COURSE_REF = canonical_lms_course_ref(COURSE)


def client(handler):
    auth = ServiceAuthSettings(mode="signed", environment="isolated", authority="api.internal",
        keys=(ServiceKey("native-read-a", ServicePurpose.NATIVE_READ, "raven.localhost", b"n" * 32),),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True)
    return RavenLibraryIdentityClient(RavenLibraryIdentitySettings(
        identity_url="https://raven.example.invalid" + LIBRARY_IDENTITY_METHOD_PATH,
        site="raven.localhost", service_auth_settings=auth),
        client=httpx.Client(transport=httpx.MockTransport(handler)))


@pytest.mark.parametrize("marker", [None, "lms-access-v0", 1, True])
def test_identity_request_and_response_require_exact_access_contract(marker):
    def handler(request):
        assert json.loads(request.content) == {"owner_user_id": OWNER, "lms_access_contract": LMS_ACCESS_CONTRACT}
        assert "signature" in request.headers
        return httpx.Response(200, json={"message": {"owner_user_id": OWNER, "enabled": True,
            "roles": ["Student"], "program": None, "course_source_ids": [], "lms_access_contract": marker}})
    with pytest.raises(LibraryIdentityUnavailable, match="contract"):
        client(handler).fetch_fresh(OWNER)


def lesson_response(**overrides):
    return {"contract_version": LMS_ACCESS_CONTRACT, "owner_user_id": OWNER, "course": COURSE,
            "allowed_lessons": ["open"], "checked_at": datetime.now(timezone.utc).isoformat(), **overrides}


def test_signed_lesson_request_is_fresh_and_bound_to_original_ids():
    calls = []
    def handler(request):
        calls.append(request)
        assert request.url.path == "/api/method/raven_chat_bridge.lms_access.authorize_lms_lessons"
        assert "signature" in request.headers and "content-digest" in request.headers
        assert request.headers["x-chat-owner"]
        assert json.loads(request.content) == {"owner_user_id": OWNER, "course": COURSE,
            "lessons": ["locked", "open"], "contract_version": LMS_ACCESS_CONTRACT}
        return httpx.Response(200, json={"message": lesson_response()})
    source = client(handler)
    for _ in range(2):
        assert source.authorize_lms_lessons(owner_user_id=OWNER, course=COURSE, lessons=("locked", "open")) == frozenset({"open"})
    assert len(calls) == 2


@pytest.mark.parametrize("changes", [
    {"owner_user_id": "someone-else"}, {"course": "other"}, {"contract_version": "old"},
    {"allowed_lessons": ["not-requested"]}, {"allowed_lessons": ["open", "open"]},
    {"allowed_lessons": [1]}, {"checked_at": "2000-01-01T00:00:00Z"}, {"checked_at": None},
])
def test_malformed_or_unbound_lesson_response_fails_closed(changes):
    source = client(lambda request: httpx.Response(200, json=lesson_response(**changes)))
    with pytest.raises(LibraryIdentityUnavailable):
        source.authorize_lms_lessons(owner_user_id=OWNER, course=COURSE, lessons=("open",))


def candidate(lesson="open", *, scope="public"):
    resource, version = uuid4(), uuid4()
    return LibrarySearchCandidate(resource, version, COURSE_REF, "chapter", scope,
        SearchLease(uuid4(), resource, version, "holder"), native_lms_course_id=COURSE if scope == "public" else None,
        native_lms_lesson_id=lesson if scope == "public" else None)


def hit(item, text=None, index=0):
    # Each resource has its own text: identical texts are one excerpt since
    # Harness² L9 (2026-11-10), which is not what these access tests are about.
    text = f"Allowed material of resource {item.resource_id}" if text is None else text
    return HybridFusedSearchHit(uuid4(), {"resource_id": str(item.resource_id), "version_id": str(item.version_id),
        "course_ref": item.course_ref, "chapter_ref": item.chapter_ref, "chunk_index": index, "page": 1,
        "scope": item.scope, "owner_user_id": OWNER if item.scope == "private" else None,
        "text": text, "text_digest": sha256(text.encode()).hexdigest(), "index_profile": "hybrid-v1"},
        collection_name=HYBRID_STUDENT_COLLECTION if item.scope == "private" else HYBRID_UNIVERSITY_COLLECTION,
        dense_score=0.8, sparse_score=None, fused_rank_score=0.8, score_basis="weighted-v1")


class Management:
    def __init__(self, items):
        self.items, self.released = items, []
    def acquire_search_candidates(self, **kwargs):
        return self.items
    def release_search_candidate(self, **kwargs):
        self.released.append(kwargs["lease_id"])


def retrieval(items, authorize, *, search=None, post=None):
    management = Management(items)
    class Search:
        def search(self, **kwargs):
            assert all(item.native_lms_lesson_id != "locked" for item in kwargs["candidates"])
            return [hit(item) for item in kwargs["candidates"]]
    service = AuthorizedLibraryRetrievalService(management=management, search=search or Search(), post_processor=post)
    decision = service.retrieve(actor=LibraryActor(OWNER, frozenset(), frozenset({COURSE_REF})),
        selection=LibrarySelection(COURSE_REF, frozenset({"chapter"})), query="Explain material",
        native_lesson_authorizer=authorize)
    return decision, management


def resolver(authorize):
    return _NativeLibraryActorResolver(identity_resolver=SimpleNamespace(authorize_lms_lessons=authorize), expected_site="site")


def test_locked_lessons_never_reach_vector_text_reranker_or_prompt_and_private_is_unaffected():
    items = [candidate("open"), candidate("locked"), candidate(scope="private")]
    calls = []
    def authorize(**kwargs):
        calls.append(kwargs)
        return frozenset({"open"})
    class Reranker:
        def score(self, query, documents):
            assert all("locked secret" not in text for text in documents)
            return [1.0] * len(documents)
    # The search assertion is the ACL-before-text seam; the real source
    # verifier and prompt builder then carry only the filtered candidates.
    decision, management = retrieval(items, resolver(authorize).authorize_native_lms_candidates,
        post=BoundedRetrievalPostProcessor(reranker=Reranker(), policy=RetrievalPostProcessingPolicy(neighbor_seeds=0)))
    prompt = build_source_grounded_prompt(question="Explain material", decision=decision, prior_messages=())
    assert {source.scope for source in prompt.sources} == {"public", "private"}
    assert lms_groups_payload(tuple([LmsSourceLessons(COURSE, ("open",))])) == [{"course": COURSE, "lessons": ["open"]}]
    assert prompt.sources[0].native_lms_course_id == COURSE
    assert prompt.sources[0].native_lms_lesson_id == "open"
    assert calls == [{"owner_user_id": OWNER, "course": COURSE, "lessons": ("locked", "open")}]
    assert set(management.released) == {item.lease.id for item in items}


@pytest.mark.parametrize("failure", [LibraryIdentityDenied("denied"), LibraryIdentityUnavailable("down")])
def test_lesson_acl_failure_happens_before_any_text_search(failure):
    item = candidate()
    management = Management([item])
    class NeverSearch:
        def search(self, **kwargs):
            pytest.fail("unauthorized vector text was read")
    def authorize(**kwargs):
        raise failure
    with pytest.raises((LibraryAccessDenied, LibraryRetrievalUnavailable)):
        AuthorizedLibraryRetrievalService(management=management, search=NeverSearch()).retrieve(
            actor=LibraryActor(OWNER, frozenset(), frozenset({COURSE_REF})),
            selection=LibrarySelection(COURSE_REF, frozenset({"chapter"})), query="Question",
            native_lesson_authorizer=resolver(authorize).authorize_native_lms_candidates)
    assert management.released == [item.lease.id]


def test_native_missing_ids_is_denied_and_private_needs_no_lesson_authorizer():
    with pytest.raises(LibraryRetrievalUnavailable):
        retrieval([replace(candidate(), native_lms_lesson_id=None)], resolver(lambda **kw: frozenset()).authorize_native_lms_candidates)
    result, _ = retrieval([candidate(scope="private")], None)
    assert result.sources[0].scope == "private"
    with pytest.raises(LibraryAccessDenied):
        retrieval([candidate()], None)


def test_sql_native_provenance_uses_original_ids_and_missing_nodes_fail_closed():
    class Session:
        def __init__(self, values): self.values = iter(values)
        def execute(self, statement): return SimpleNamespace(scalar_one_or_none=lambda: next(self.values))
    resource = SimpleNamespace(scope="public", lms_source_key="source-key", course_ref=COURSE_REF, lesson_ref="opaque-alias")
    assert _native_lms_resource_ids(Session([COURSE, "native lesson"]), resource) == (COURSE, "native lesson")
    with pytest.raises(LibraryAccessDenied):
        _native_lms_resource_ids(Session([COURSE, None]), resource)
    assert _native_lms_resource_ids(None, SimpleNamespace(scope="private")) == (None, None)


def decision_for(sources=()):
    return _native_answer_decision(outcome="outside_sources", prompt_version=SOURCE_GROUNDED_PROMPT_VERSION,
        library_context=SimpleNamespace(prompt=SimpleNamespace(sources=sources),
            decision=SimpleNamespace(sources=(candidate("locked"),), threshold_status="not_configured", post_processing_status="vector_baseline")),
        citation_valid_count=0, citation_unknown_count=0, finish_reason="stop")


def test_durable_evidence_is_actual_prompt_sources_even_when_answer_cites_none():
    result, _ = retrieval([candidate()], resolver(lambda **kw: frozenset({"open"})).authorize_native_lms_candidates)
    decision = decision_for(result.sources)
    assert decision.valid_citation_count == 0
    assert decision.lms_source_lessons == (LmsSourceLessons(COURSE, ("open",)),)
    assert NativeAnswerDecision.from_canonical_json(decision.canonical_json) == decision
    assert decision_for().lms_source_lessons == ()
    legacy = replace(decision, lms_access_contract=None, lms_source_lessons=None)
    assert "lms_source_lessons" not in legacy.canonical_json
    assert NativeAnswerDecision.from_canonical_json(legacy.canonical_json).lms_source_lessons is None


def test_answer_and_exact_lms_evidence_are_persisted_together_and_legacy_absence_is_preserved():
    decision = decision_for((candidate(),))
    row = SimpleNamespace(kind="answer", owner_user_id=OWNER, chat_id=None, reply_message_id=None,
        answer_reason=None, answer_content=None, answer_content_digest=None, answer_decision_json=None, lease_fence=4)
    repository = RagChatJobRepository(SimpleNamespace(get=lambda model, identity: row))
    repository._active_lease = lambda **kwargs: row
    from scr.stores.access import StudentAccessContext
    # The no-context general-knowledge declaration is required by the real
    # writer; provenance lives in the same assigned decision JSON.
    from scr.DB.schemas.native_library import OUTSIDE_SOURCES_DECLARATIONS, OUTSIDE_SOURCES_SEPARATOR
    content = OUTSIDE_SOURCES_DECLARATIONS["en"] + OUTSIDE_SOURCES_SEPARATOR + "Synthetic answer"
    repository.persist_native_answer_if_fenced(job_id=uuid4(), lease_fence=4,
        access=StudentAccessContext(user_id=OWNER, role="student", course_offering_ids=()),
        content=content, answer_decision=decision)
    assert row.answer_content == content and row.answer_decision_json == decision.canonical_json
    assert repository.load_native_answer_lms_provenance_for_delivery(job_id=uuid4(), lease_fence=4) == (LmsSourceLessons(COURSE, ("open",)),)
    row.answer_decision_json = replace(decision, lms_access_contract=None, lms_source_lessons=None).canonical_json
    assert repository.load_native_answer_lms_provenance_for_delivery(job_id=uuid4(), lease_fence=4) is None


@pytest.mark.parametrize("groups", [None, [{"course": "c", "lessons": []}], [{"course": "c", "lessons": ["b", "a"]}],
    [{"course": "c", "lessons": ["a", "a"]}], [{"course": "c", "lessons": ["a"], "extra": True}],
    [{"course": "c", "lessons": ["a"]}] * 9])
def test_callback_rejects_missing_or_noncanonical_provenance(groups):
    with pytest.raises((ValidationError, ValueError)):
        RavenDeliveryCallback(job_id=uuid4(), owner_user_id=OWNER, channel_id="thread", question_message_id="question",
            reply_message_id=uuid4(), question_digest="a" * 64, reply="answer", lms_access_contract=LMS_ACCESS_CONTRACT,
            lms_source_lessons=groups)


def test_disallowed_search_result_is_rejected_before_reranker_even_when_backend_returns_it():
    open_item, locked_item = candidate(), candidate("locked")
    class Search:
        def search(self, **kwargs):
            assert kwargs["candidates"] == [open_item]
            return [hit(locked_item, "locked secret")]
    class Reranker:
        def score(self, query, documents):
            pytest.fail("unauthorized text reached reranker")
    with pytest.raises(LibraryRetrievalUnavailable):
        retrieval([open_item, locked_item], resolver(lambda **kwargs: frozenset({"open"})).authorize_native_lms_candidates,
            search=Search(), post=BoundedRetrievalPostProcessor(reranker=Reranker()))


def test_native_lesson_authorization_batches_large_courses_before_text_reads():
    items = tuple(candidate(f"lesson-{index:03d}") for index in range(201))
    batches = []
    def authorize(**kwargs):
        batches.append(kwargs["lessons"])
        return frozenset(kwargs["lessons"])
    assert resolver(authorize).authorize_native_lms_candidates(owner_user_id=OWNER, candidates=items) == items
    assert [len(batch) for batch in batches] == [100, 100, 1]


def test_neighbor_widening_retains_original_native_lesson_provenance():
    from scr.stores.library.retrieval_context import _merge_neighbor_context
    item = candidate()
    result, _ = retrieval([item], resolver(lambda **kwargs: frozenset({"open"})).authorize_native_lms_candidates)
    source = result.sources[0]
    widened, = _merge_neighbor_context(sources=(source,), neighbors={source.point_id: (hit(item, "Neighbor material", index=1),)},
                                     owner_user_id=OWNER)
    assert widened.text == f"Allowed material of resource {item.resource_id}\nNeighbor material"
    assert widened.chunk_indexes == (0, 1)
    assert (widened.native_lms_course_id, widened.native_lms_lesson_id) == (COURSE, "open")
    assert decision_for((widened,)).lms_source_lessons == (LmsSourceLessons(COURSE, ("open",)),)
    with pytest.raises(LibraryRetrievalUnavailable):
        _merge_neighbor_context(sources=(source,), neighbors={source.point_id: (hit(candidate("locked"), "secret", index=1),)},
                                owner_user_id=OWNER)


def dispatcher_fixture(provenance, *, failing=False):
    from scr.integrations.raven_job_contract import RavenDeliveryReceipt
    job = SimpleNamespace(id=uuid4(), owner_identity_epoch="a" * 64, kind="answer", chat_id=None, question="Question", question_digest="a" * 64,
        site="site", channel_id="thread", owner_user_id=OWNER, question_message_id="question", source_revision=1,
        lease_fence=4, reply_message_id=None)
    callbacks, transitions = [], []
    async def deliver(payload):
        callbacks.append(payload.model_dump(mode="json"))
        if failing and len(callbacks) == 1:
            raise RavenDeliveryError("timeout")
        return RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id=str(payload.reply_message_id))
    dispatcher = RavenJobDispatcher(retirement_worker_barrier=_admitted_barrier(), session_factory=lambda: None, chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(deliver=deliver), settings=RavenJobRuntimeSettings(),
        native_worker_store_factory=lambda: None, native_generation_handler=lambda job: None, native_only=True)
    async def worker(method, **kwargs):
        if method == "load_native_answer_for_delivery": return "Persisted exact answer"
        if method == "load_native_answer_lms_provenance_for_delivery": return provenance
        if method == "record_native_delivery_receipt_and_enqueue_followups": return None
        raise AssertionError(method)
    async def repo(method, **kwargs): transitions.append((method, kwargs))
    dispatcher._native_worker_call, dispatcher._repo_call = worker, repo
    dispatcher._schedule_job_preview = lambda *args, **kwargs: None
    return dispatcher, job, callbacks, transitions


def test_delivery_retry_uses_identical_persisted_groups_and_never_reconstructs_selection():
    dispatcher, job, callbacks, transitions = dispatcher_fixture((LmsSourceLessons(COURSE, ("open",)),), failing=True)
    async def scenario():
        await dispatcher._run_claimed_delivery(job)
        await dispatcher._run_claimed_delivery(job)
    asyncio.run(scenario())
    assert len(callbacks) == 2 and callbacks[0] == callbacks[1]
    assert callbacks[0]["lms_source_lessons"] == [{"course": COURSE, "lessons": ["open"]}]
    assert callbacks[0]["lms_access_contract"] == LMS_ACCESS_CONTRACT
    assert transitions[0][0] == "reschedule_delivery"


def test_legacy_delivery_missing_evidence_never_invents_empty_groups_or_calls_bridge():
    dispatcher, job, callbacks, transitions = dispatcher_fixture(None)
    asyncio.run(dispatcher._run_claimed_delivery(job))
    assert callbacks == []
    assert transitions == [("fail_delivery_terminal", {"job_id": job.id, "lease_fence": 4, "failure_kind": "missing_lms_provenance"})]


def test_failure_notice_has_explicit_empty_groups_because_it_uses_no_lesson_content():
    dispatcher, job, callbacks, transitions = dispatcher_fixture(None)
    job.failure_kind = "library_context_unavailable"
    asyncio.run(dispatcher._run_claimed_failure_notice(job))
    assert len(callbacks) == 1
    assert callbacks[0]["lms_source_lessons"] == [] and callbacks[0]["lms_access_contract"] == LMS_ACCESS_CONTRACT
    assert transitions[0][0] == "record_failure_notice_receipt"


def test_provenance_utf8_budget_accepts_exact_boundary_and_rejects_one_more_byte():
    from scr.shared.lms_access import MAX_LMS_PROVENANCE_BYTES, parse_lms_groups
    # Each lesson remains <=140 chars; adjust only the final name so
    # the canonical UTF-8 group payload is exactly the reviewed budget.
    names = [f"{index:03d}-" + "a" * 136 for index in range(114)]
    names[0] = "000-" + "ا" * 68
    base = [{"course": "c", "lessons": names[:57]}, {"course": "d", "lessons": names[57:]}]
    names = base[1]["lessons"]
    remaining = MAX_LMS_PROVENANCE_BYTES - len(json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode())
    assert 3 < remaining < 143
    names.append("z" * (remaining - 3))
    assert len(json.dumps(base, ensure_ascii=False, separators=(",", ":")).encode()) == MAX_LMS_PROVENANCE_BYTES
    assert lms_groups_payload(parse_lms_groups(base)) == base
    names[-1] += "z"
    with pytest.raises(ValueError, match="byte budget"):
        parse_lms_groups(base)


@pytest.mark.parametrize("extra", [0, 1])
def test_exact_serialized_callback_limit_accounts_for_quotes_newlines_and_unicode(extra):
    from scr.integrations.raven_job_contract import RavenBridgeDeliveryClient, RavenDeliverySettings, RavenDeliveryTerminal
    payload = RavenDeliveryCallback(job_id=uuid4(), owner_user_id=OWNER, channel_id="thread", question_message_id="question",
        reply_message_id=uuid4(), question_digest="a" * 64, reply="a", lms_access_contract=LMS_ACCESS_CONTRACT, lms_source_lessons=[])
    base = payload.model_dump(mode="json")
    overhead = len(json.dumps({**base, "reply": ""}, ensure_ascii=False, separators=(",", ":")).encode())
    escaped_target = 98_304 - overhead + extra
    prefix = '"' * 32_000 + '\n' * 1_000 + 'العربية'
    escaped_prefix = len(json.dumps(prefix, ensure_ascii=False).encode()) - 2
    payload = payload.model_copy(update={"reply": prefix + "a" * (escaped_target - escaped_prefix)})
    assert len(payload.reply.encode()) <= 65_535
    assert len(json.dumps(payload.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")).encode()) == 98_304 + extra
    posted = []
    async def handler(request):
        posted.append(request)
        return httpx.Response(200, json={"message": {"job_id": str(payload.job_id), "status": "delivered"}})
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as transport:
            delivery = RavenBridgeDeliveryClient(RavenDeliverySettings(callback_url="https://raven.invalid/callback", callback_token="x" * 32), client=transport)
            delivery._headers = lambda **kwargs: {"content-type": "application/json"}
            if extra:
                with pytest.raises(RavenDeliveryTerminal, match="encoded byte limit"):
                    await delivery.deliver(payload)
            else:
                await delivery.deliver(payload)
    asyncio.run(scenario())
    assert len(posted) == (0 if extra else 1)
