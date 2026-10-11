from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import scr.integrations.raven_analytics_service as analytics_module
from scr.integrations.raven_analytics_service import (
    RavenAnalyticsAdminSettings,
    RavenTrainingDraftRequest,
    RavenTrainingEditRequest,
    RavenTrainingListRequest,
    analytics_router,
)
from scr.integrations.service_auth import SignedServiceAuthMiddleware
from scr.shared.service_auth import (
    MAX_SIGNED_BODY_BYTES,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceKey,
    ServicePurpose,
    sign_http_request,
)


class _Replay:
    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        return True


def _summary() -> dict[str, object]:
    return {
        "window": {"start_at": "2026-09-30T00:00:00Z", "end_at": "2026-09-30T01:00:00Z"},
        "chat_events": {
            "count": 0, "open_count": 0, "observed_unique_sessions": 0,
            "observed_focus_seconds": 0, "focus_pair_count": 0, "focus_unmatched_count": 0,
        },
        "questions": 0,
        "question_scope": {"legacy_projection_count": 0, "native_accepted_count": 0, "native_basis": "accepted_native_answer_jobs"},
        "model_runs": {
            "count": 0,
            "outcomes": {"succeeded": 0, "failed": 0, "uncertain": 0, "started": 0, "cancelled": 0},
            "usage": {
                "known_run_count": 0, "unknown_run_count": 0, "input_tokens": None,
                "input_unknown_count": 0, "output_tokens": None, "output_unknown_count": 0,
                "total_tokens": None, "total_unknown_count": 0,
            },
        },
        "latency_ms": {"sample_count": 0, "average": None, "scope": "gateway_call_only"},
        "peak_hours": [],
        "chats": [],
    }


def _headers(*, key: ServiceKey, body: bytes, nonce: str) -> dict[str, str]:
    return sign_http_request(
        ServiceAuthRequest(
            method="POST",
            scheme="http",
            authority="rag-chat-api:8080",
            path="/v1/admin/analytics/report",
            query="",
            headers={"content-type": "application/json"},
            body=body,
        ),
        key=key,
        owner_user_id=None,
        channel_id=None,
        nonce=nonce,
        created=datetime.now(UTC),
    )


def test_signed_admin_scope_needs_reviewer_and_cursor_secret_not_a_legacy_bearer(monkeypatch) -> None:
    """Admin authorization is an independent RFC9421 scope in signed mode."""

    admin_key = ServiceKey(
        key_id="admin-a", purpose=ServicePurpose.ADMIN, site="raven.localhost", secret=b"a" * 32
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="rag-chat-api:8080", keys=(admin_key,),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _Replay()
    app.state.raven_chat_settings = SimpleNamespace(site="raven.localhost", service_token="bridge" * 8)
    app.state.raven_analytics_admin_settings = RavenAnalyticsAdminSettings(
        reviewer_user_id="reviewer-a", cursor_secret="c" * 32
    )
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    app.include_router(analytics_router)

    class _Service:
        async def summary(self, **payload):
            return _summary()

    monkeypatch.setattr(analytics_module, "_mounted_service", lambda request: _Service())
    body = b'{"start_at":"2026-09-30T00:00:00Z","end_at":"2026-09-30T01:00:00Z"}'
    with TestClient(app, base_url="http://rag-chat-api:8080") as client:
        accepted = client.post("/v1/admin/analytics/report", content=body, headers=_headers(key=admin_key, body=body, nonce="a" * 24))
        assert accepted.status_code == 200
        assert accepted.json()["questions"] == 0

        wrong_key = ServiceKey(
            key_id="jobs-a", purpose=ServicePurpose.JOBS, site="raven.localhost", secret=b"j" * 32
        )
        rejected = client.post("/v1/admin/analytics/report", content=body, headers=_headers(key=wrong_key, body=body, nonce="j" * 24))
    assert rejected.status_code == 401


def test_training_draft_requires_exactly_one_verified_lineage_shape() -> None:
    legacy_chat = uuid4()
    question = uuid4()
    answer = uuid4()
    run = uuid4()

    # The retired projection lineage (2026-10-06) is refused at validation --
    # whether ``legacy`` is explicit or, as before, implied by omitting the
    # source -- instead of answering 500 from a dropped ``chats`` table.
    for retired in (
        {"source": "legacy", "chat_id": legacy_chat, "question_message_id": question,
         "answer_message_id": answer, "dataset_version": "synthetic-v1"},
        {"chat_id": legacy_chat, "question_message_id": question,
         "answer_message_id": answer, "dataset_version": "synthetic-v1"},
    ):
        with pytest.raises(ValueError):
            RavenTrainingDraftRequest(**retired)

    native = RavenTrainingDraftRequest(
        source="native",
        chat_id=legacy_chat,
        native_question_message_id="native-question-a",
        native_answer_message_id="native-answer-a",
        dataset_version="synthetic-v1",
        model_run_id=run,
    )
    assert native.model_run_id == run

    with pytest.raises(ValueError, match="native training requires model run provenance"):
        RavenTrainingDraftRequest(
            source="native",
            chat_id=legacy_chat,
            native_question_message_id="native-question-a",
            native_answer_message_id="native-answer-a",
            dataset_version="synthetic-v1",
        )
    with pytest.raises(ValueError):
        RavenTrainingDraftRequest(
            source="native",
            chat_id=legacy_chat,
            question_message_id=question,
            answer_message_id=answer,
            native_question_message_id="native-question-a",
            native_answer_message_id="native-answer-a",
            dataset_version="synthetic-v1",
            model_run_id=run,
        )


def test_admin_request_bounds_and_signed_settings_do_not_fall_back_to_legacy_token(monkeypatch) -> None:
    with pytest.raises(ValueError):
        RavenTrainingEditRequest(completion_snapshot="x", expected_review_version=-1)
    with pytest.raises(ValueError):
        RavenTrainingListRequest(limit=100)

    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "signed")
    monkeypatch.setenv("RAVEN_ANALYTICS_ADMIN_REVIEWER_USER_ID", "reviewer-a")
    monkeypatch.setenv("RAVEN_ANALYTICS_ADMIN_CURSOR_SECRET", "c" * 32)
    monkeypatch.setenv("RAVEN_ANALYTICS_ADMIN_TOKEN", "legacy-token-should-not-be-used" * 2)
    settings = RavenAnalyticsAdminSettings.from_environment()

    assert settings is not None
    assert settings.reviewer_user_id == "reviewer-a"
    assert settings.token is None
    assert settings.cursor_secret == "c" * 32
