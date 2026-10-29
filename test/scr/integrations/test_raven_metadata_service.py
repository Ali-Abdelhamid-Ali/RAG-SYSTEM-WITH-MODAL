from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

import scr.DB.crud.jobs as jobs
from scr.DB.schemas.native_library import NativeAnswerDecision
from scr.integrations.raven_metadata_service import RavenMetadataService, _public_job_state, _utc_rfc3339


class _WorkerStore:
    calls: list[tuple[str, dict]] = []
    status = SimpleNamespace(id=uuid4(), state="uncertain", failure_kind=None, updated_at=datetime(2026, 10, 1, 12, 0, tzinfo=UTC))

    def __init__(self, _session_factory) -> None:
        pass

    def get_owned_answer_job(self, **kwargs):
        self.calls.append(("status", kwargs))
        return self.status

    def cancel_uncertain_answer(self, **kwargs):
        self.calls.append(("cancel", kwargs))
        return True


def _service(monkeypatch) -> RavenMetadataService:
    _WorkerStore.calls = []
    monkeypatch.setattr(jobs, "RagChatJobWorkerStore", _WorkerStore)
    return RavenMetadataService(session_factory=object(), adapter=SimpleNamespace(site="raven.localhost"))


def test_metadata_service_binds_status_and_cancel_to_the_native_owner(monkeypatch) -> None:
    """``active_facts`` was caller-less (it read the retired projection facts) and went with it."""
    service = _service(monkeypatch)

    async def scenario() -> None:
        status = await service.job_status(
            owner_user_id=" student-a ", channel_id=" thread-a ", question_message_id=" source-a ", source_revision=2
        )
        cancelled = await service.cancel_uncertain_job(
            owner_user_id=" student-a ", channel_id=" thread-a ", question_message_id=" source-a ", source_revision=2
        )
        assert status["status"] == "uncertain"
        assert cancelled is True

    asyncio.run(scenario())
    status_call, cancel_call = _WorkerStore.calls
    assert status_call[1]["access"].user_id == "student-a"
    assert status_call[1]["site"] == "raven.localhost"
    assert status_call[1]["channel_id"] == "thread-a"
    assert status_call[1]["question_message_id"] == "source-a"
    assert status_call[1]["source_revision"] == 2
    assert cancel_call[1]["access"].user_id == "student-a"
    assert not hasattr(service, "active_facts")


def test_metadata_public_state_mapping_and_missing_owner_record_are_safe(monkeypatch) -> None:
    assert _public_job_state("pending", None) == "queued"
    assert _public_job_state("answered", None) == "delivering"
    assert _public_job_state("failed", "stale_source") == "stale"
    assert _public_job_state("failed", "cancelled") == "cancelled"
    assert _public_job_state("failed", "anything_else") == "failed"
    assert _utc_rfc3339(datetime(2026, 10, 1, 12, 0)) == "2026-10-01T12:00:00Z"

    service = _service(monkeypatch)
    _WorkerStore.status = None
    with pytest.raises(PermissionError):
        asyncio.run(service.job_status(owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a"))


def test_metadata_status_projects_only_fenced_terminal_reason(monkeypatch) -> None:
    service = _service(monkeypatch)
    _WorkerStore.status = SimpleNamespace(
        id=uuid4(),
        state="delivered",
        failure_kind=None,
        updated_at=datetime(2026, 10, 1, 12, 0, tzinfo=UTC),
        answer_decision=NativeAnswerDecision(
            outcome="model", finish_reason="length", citation_status="valid",
            valid_citation_count=1, unknown_citation_count=0, source_count=1, threshold_status="configured",
            post_processing_status="vector_baseline", query_status="deterministic_baseline",
            fallback_status="none", prompt_version="raven-native-library-answer-v1",
        ),
    )
    status = asyncio.run(service.job_status(owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a"))
    assert status["terminal"] == {
        "outcome": "model", "finish_reason": "length", "fallback_status": "none",
    }
    assert "source_count" not in status["terminal"]


def test_metadata_citations_return_only_display_safe_durable_fields(monkeypatch) -> None:
    import scr.DB.crud.native_answer_evidence as native_answer_evidence

    class _Session:
        def __enter__(self): return self
        def __exit__(self, *_args): return False

    class _Citations:
        def __init__(self, _session): pass
        def list_delivered_native_library_citations(self, *, question):
            assert question.message_id == "source-a"
            return (SimpleNamespace(label="S1", title="Eye anatomy", page_number_zero_based=2, rank=1, scope="public"),)

    monkeypatch.setattr(native_answer_evidence, "NativeAnswerEvidenceRepository", _Citations)
    service = RavenMetadataService(session_factory=lambda: _Session(), adapter=SimpleNamespace(site="raven.localhost"))
    question = SimpleNamespace(message_id="source-a")
    citations = asyncio.run(service.library_citations(question=question))
    assert citations == [{"label": "S1", "title": "Eye anatomy", "page_number_zero_based": 2, "rank": 1, "scope": "public"}]
    assert "url" not in citations[0] and "path" not in citations[0]


def test_metadata_relevance_is_label_only_and_pairs_raw_logit_with_sigmoid(monkeypatch) -> None:
    import scr.DB.crud.native_answer_evidence as native_answer_evidence

    class _Session:
        def __enter__(self): return self
        def __exit__(self, *_args): return False

    class _Citations:
        def __init__(self, _session): pass
        def native_library_citation_state_for_reply(self, *, answer):
            assert answer.message_id == "reply-a"
            return "available"
        def list_delivered_native_library_citations_for_reply(self, *, answer):
            return (SimpleNamespace(
                label="S1", title="must not leak", page_number_zero_based=2, page_numbers_zero_based=None,
                rank=1, scope="private", reranker_score=-2.0,
            ),)

    monkeypatch.setattr(native_answer_evidence, "NativeAnswerEvidenceRepository", _Citations)
    service = RavenMetadataService(session_factory=lambda: _Session(), adapter=SimpleNamespace(site="raven.localhost"))
    metadata = asyncio.run(service.library_relevance_for_reply(
        owner_user_id="student-a", channel_id="thread-a", reply_message_id="reply-a",
    ))
    assert metadata["state"] == "available"
    assert metadata["sources"][0]["label"] == "S1"
    assert metadata["sources"][0]["reranker_score"] == -2.0
    assert 0 < metadata["sources"][0]["reranker_relevance"] < 0.5
    assert metadata["sources"][0]["reranker_relevance_transform"] == "sigmoid-v1"
    assert "title" not in metadata["sources"][0] and "scope" not in metadata["sources"][0]


def test_metadata_reply_citations_bind_only_the_authenticated_durable_reply(monkeypatch) -> None:
    import scr.DB.crud.native_answer_evidence as native_answer_evidence

    class _Session:
        def __enter__(self): return self
        def __exit__(self, *_args): return False

    class _Citations:
        def __init__(self, _session): pass
        def native_library_citation_state_for_reply(self, *, answer):
            assert answer.owner_user_id == "student-a"
            return "available"
        def list_delivered_native_library_citations_for_reply(self, *, answer):
            assert answer.owner_user_id == "student-a"
            assert answer.site == "raven.localhost"
            assert answer.channel_id == "thread-a"
            assert answer.message_id == "reply-a"
            return (SimpleNamespace(label="S1", title="Eye anatomy", page_number_zero_based=0, rank=1, scope="private"),)

    monkeypatch.setattr(native_answer_evidence, "NativeAnswerEvidenceRepository", _Citations)
    service = RavenMetadataService(session_factory=lambda: _Session(), adapter=SimpleNamespace(site="raven.localhost"))
    citations = asyncio.run(
        service.library_citations_for_reply(
            owner_user_id=" student-a ", channel_id=" thread-a ", reply_message_id=" reply-a "
        )
    )
    assert citations == {"state": "available", "citations": [{"label": "S1", "title": "Eye anatomy", "page_number_zero_based": 0, "rank": 1, "scope": "private"}]}
    assert all("path" not in citation and "url" not in citation and "text" not in citation for citation in citations["citations"])


def test_metadata_reply_citations_reports_pending_without_reading_a_partial_projection(monkeypatch) -> None:
    import scr.DB.crud.native_answer_evidence as native_answer_evidence

    class _Session:
        def __enter__(self): return self
        def __exit__(self, *_args): return False

    class _Citations:
        def __init__(self, _session): pass
        def native_library_citation_state_for_reply(self, *, answer):
            assert answer.message_id == "reply-a"
            return "pending"
        def list_delivered_native_library_citations_for_reply(self, **_kwargs):
            pytest.fail("a pending receipt must not project citations")

    monkeypatch.setattr(native_answer_evidence, "NativeAnswerEvidenceRepository", _Citations)
    service = RavenMetadataService(session_factory=lambda: _Session(), adapter=SimpleNamespace(site="raven.localhost"))
    assert asyncio.run(service.library_citations_for_reply(owner_user_id="student-a", channel_id="thread-a", reply_message_id="reply-a")) == {"state": "pending", "citations": []}


def test_metadata_reply_terminal_projects_only_fenced_completion_fields(monkeypatch) -> None:
    class _TerminalStore:
        def __init__(self, _session_factory): pass
        def get_owned_native_answer_decision_for_reply(self, **kwargs):
            assert kwargs["access"].user_id == "student-a"
            assert kwargs["site"] == "raven.localhost"
            assert kwargs["channel_id"] == "thread-a"
            assert kwargs["raven_reply_message_id"] == "reply-a"
            return SimpleNamespace(
                state="available",
                answer_decision=NativeAnswerDecision(
                    outcome="model", finish_reason="length", citation_status="valid",
                    valid_citation_count=1, unknown_citation_count=0, source_count=1, threshold_status="configured",
                    post_processing_status="vector_baseline", query_status="deterministic_baseline",
                    fallback_status="none", prompt_version="raven-native-library-answer-v1",
                ),
            )

    monkeypatch.setattr(jobs, "RagChatJobWorkerStore", _TerminalStore)
    service = RavenMetadataService(session_factory=object(), adapter=SimpleNamespace(site="raven.localhost"))
    assert asyncio.run(service.terminal_answer_for_reply(
        owner_user_id=" student-a ", channel_id=" thread-a ", reply_message_id=" reply-a "
    )) == {
        "state": "available",
        "terminal": {"outcome": "model", "finish_reason": "length", "fallback_status": "none"},
    }


def test_metadata_projects_service_owned_visual_observation_without_sources(monkeypatch) -> None:
    service = _service(monkeypatch)
    _WorkerStore.status = SimpleNamespace(
        id=uuid4(), state="delivered", failure_kind=None,
        updated_at=datetime(2026, 10, 1, 12, 0, tzinfo=UTC),
        answer_decision=NativeAnswerDecision(
            outcome="model", finish_reason="stop", citation_status="not_applicable",
            valid_citation_count=0, unknown_citation_count=0, source_count=0,
            threshold_status="not_configured", post_processing_status="vector_baseline",
            query_status="deterministic_baseline", fallback_status="none",
            prompt_version="raven-native-image-observation-v1",
            observation_kind="visual_observation",
        ),
    )
    status = asyncio.run(service.job_status(owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a"))
    assert status["terminal"] == {
        "outcome": "model", "finish_reason": "stop", "fallback_status": "none",
        "observation_kind": "visual_observation",
    }


def _outside_sources(**override) -> NativeAnswerDecision:
    values = dict(
        outcome="outside_sources", finish_reason="stop", citation_status="missing",
        valid_citation_count=0, unknown_citation_count=0, source_count=2, threshold_status="configured",
        post_processing_status="vector_baseline", query_status="deterministic_baseline",
        fallback_status="none", prompt_version="raven-native-library-answer-v5",
    )
    return NativeAnswerDecision(**(values | override))


@pytest.mark.parametrize("decision,terminal", (
    (_outside_sources(), {"outcome": "outside_sources", "finish_reason": "stop", "fallback_status": "none"}),
    (
        _outside_sources(citation_status="not_applicable", source_count=0, fallback_status="no_context",
                         finish_reason="length"),
        {"outcome": "outside_sources", "finish_reason": "length", "fallback_status": "no_context"},
    ),
))
def test_metadata_publishes_outside_sources_as_is(monkeypatch, decision, terminal) -> None:
    """The API is the source of truth (M5.3); only the bridge projects it for the frozen UI."""
    service = _service(monkeypatch)
    _WorkerStore.status = SimpleNamespace(
        id=uuid4(), state="delivered", failure_kind=None,
        updated_at=datetime(2026, 10, 1, 12, 0, tzinfo=UTC), answer_decision=decision,
    )
    status = asyncio.run(service.job_status(owner_user_id="student-a", channel_id="thread-a", question_message_id="source-a"))
    assert status["terminal"] == terminal


@pytest.mark.parametrize("forged", (
    {"finish_reason": None},
    {"finish_reason": "provider_debug"},
    {"fallback_status": "clarification"},
    {"observation_kind": "visual_observation"},
))
def test_metadata_withholds_a_broken_outside_sources_terminal(forged) -> None:
    from scr.integrations.raven_metadata_service import _public_terminal_answer_metadata

    values = {
        "outcome": "outside_sources", "finish_reason": "stop", "fallback_status": "none", "observation_kind": None,
    }
    assert _public_terminal_answer_metadata(SimpleNamespace(**values)) == {
        "outcome": "outside_sources", "finish_reason": "stop", "fallback_status": "none",
    }
    assert _public_terminal_answer_metadata(SimpleNamespace(**(values | forged))) is None
