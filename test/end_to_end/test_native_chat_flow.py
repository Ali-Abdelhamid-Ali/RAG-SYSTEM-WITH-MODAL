"""Guarded component integration for the native Raven answer lifecycle.

This is deliberately not a network, browser, or paid-MedMo test.  It crosses
real signed FastAPI route handling, the disposable MariaDB ledger, the native
worker, SQL telemetry, and receipt transaction.  The three business-system
edges are fixtures: trusted Raven evidence/history, Gateway provider transport,
and Raven callback delivery. Replay and lease objects are explicit local
infrastructure fixtures, not claims about Redis integration.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
import json
import logging
import re
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scr.DB.crud.jobs import RagChatJobNativeStore, RagChatJobRepository
from scr.DB.models.model_run import ModelRun
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.user_memory_fact import UserMemoryFact
from scr.integrations.model_telemetry import SQLAlchemyModelRunRecorder
from scr.integrations.raven_chat_service import (
    MedMoHttpChatClient,
    RavenChatServiceSettings,
    install_raven_chat_routes,
)
from scr.integrations.raven_job_contract import RavenDeliveryReceipt
from scr.integrations.raven_job_service import (
    NativeRavenConversationStateStore,
    NativeRavenJobGenerationHandler,
    RavenJobDispatcher,
    RavenJobRuntimeSettings,
    RavenJobService,
)
from scr.integrations.raven_native_source import (
    RavenNativeJobLifecycle,
    RavenNativeSourceAdapter,
    RavenNativeSourceCandidate,
    VerifiedRavenSource,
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
from scr.stores.Orchestration.memory_store import SQLChatMemoryOrchestrator
from scr.stores.access.backend_client import StudentAccessContext


_SITE = "synthetic.e2e.test"
_OWNER = "synthetic.student@example.invalid"
_CHANNEL = "thread-native-flow"
_SOURCE = "message-native-flow"
_QUESTION = "What is the synthetic answer?"
_ANSWER = "The synthetic answer is durable."


class _ReplayStore:
    """In-memory replay fixture; it proves route verification, not Redis durability."""

    def __init__(self) -> None:
        self._keys: set[str] = set()

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        assert ttl_seconds > 0
        if key in self._keys:
            return False
        self._keys.add(key)
        return True


class _StageCapture(logging.Handler):
    """Capture only the worker's content-free stage records for this test."""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage().startswith("raven_job_stage "):
            self.messages.append(record.getMessage())


class _RavenResolver:
    """The explicit trusted Raven reader fixture boundary."""

    def resolve(self, *, access, site: str, channel_id: str, message_id: str) -> RavenNativeSourceCandidate:
        assert (access.user_id, site, channel_id, message_id) == (_OWNER, _SITE, _CHANNEL, _SOURCE)
        now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
        return RavenNativeSourceCandidate(
            owner_user_id=_OWNER,
            assigned_bot_id="synthetic-bot",
            conversation_channel_id=_CHANNEL,
            message_channel_id=_CHANNEL,
            source_title=None,
            channel_created_at=now,
            channel_last_activity_at=now,
            message_id=_SOURCE,
            content=_QUESTION,
            content_type="plain",
            message_created_at=now,
            role="user",
            source_revision=1,
        )


class _VerifiedHistory:
    """The same trusted Raven fixture supplies the bounded worker history."""

    def __init__(self, source: VerifiedRavenSource) -> None:
        self._source = source

    def history_through_source(self, *, access, channel_id: str, message_id: str, limit: int, expected_final_role: str):
        assert access.user_id == _OWNER
        assert (channel_id, message_id, expected_final_role) == (_CHANNEL, _SOURCE, "user")
        assert limit >= 1
        return (self._source,)

    def resolve_verified_message(self, *, access, channel_id: str, message_id: str, expected_role: str):
        assert expected_role == "user"
        return self._source


class _Lease:
    async def assert_held(self) -> None:
        return None

    async def release(self) -> None:
        return None


class _Leases:
    async def acquire(self, *, key: str, lease_seconds: float) -> _Lease:
        assert key == f"raven-chat:{_SITE}:{_CHANNEL}"
        assert lease_seconds > 0
        return _Lease()


class _Delivery:
    """The explicit Raven callback fixture boundary, with a committed name."""

    def __init__(self) -> None:
        self.payloads = []

    async def deliver(self, payload):
        self.payloads.append(payload)
        return RavenDeliveryReceipt(job_id=payload.job_id, raven_reply_message_id=str(payload.reply_message_id))


@dataclass
class _NativeChat:
    _settings: RavenChatServiceSettings
    _llm: MedMoHttpChatClient
    _leases: _Leases
    _memory: SQLChatMemoryOrchestrator


def _settings() -> RavenChatServiceSettings:
    return RavenChatServiceSettings(
        site=_SITE,
        service_token="s" * 32,
        database_url="mysql+pymysql://synthetic/guarded",
        redis_url="redis://synthetic:6379/0",
        model_gateway_url="http://synthetic-gateway.test",
        model_gateway_api_key="k" * 32,
        medmo_model="synthetic-model",
        request_timeout_seconds=30,
        lock_lease_seconds=40,
        history_limit=4,
        history_char_budget=12_000,
        memory_token_budget=512,
        max_new_tokens=64,
    )


def _fake_provider(request: httpx.Request, calls: list[httpx.Request]) -> httpx.Response:
    """Single synthetic provider boundary; usage is intentionally provider-labelled."""

    assert request.url == httpx.URL("http://synthetic-gateway.test/v1/chat/completions")
    assert request.method == "POST"
    assert "signature" in {name.lower() for name in request.headers}
    payload = json.loads(request.content)
    assert payload["model"] == "synthetic-model"
    # This integration deliberately uses the non-streaming worker branch.
    assert payload.get("stream") is None
    assert payload["messages"][-1] == {"role": "user", "content": _QUESTION}
    calls.append(request)
    return httpx.Response(
        200,
        json={
            "id": "synthetic-provider-run",
            "model": "synthetic-model",
            "choices": [{"message": {"content": _ANSWER}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
        },
    )


def _app_and_runtime(migrated_native_schema):
    sessions = sessionmaker(bind=migrated_native_schema, autoflush=False, expire_on_commit=False)
    key = ServiceKey(key_id="jobs-e2e", purpose=ServicePurpose.JOBS, site=_SITE, secret=b"j" * 32)
    auth = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="native-e2e.test",
        keys=(key,),
        replay_redis_url="redis://replay.example/0",
        allow_insecure_same_host_http=True,
    )
    gateway_auth = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="synthetic-gateway.test",
        keys=(ServiceKey(key_id="gateway-e2e", purpose=ServicePurpose.GATEWAY, site=_SITE, secret=b"g" * 32),),
        replay_redis_url="redis://replay.example/0",
        allow_insecure_same_host_http=True,
    )
    provider_calls: list[httpx.Request] = []
    provider = MedMoHttpChatClient(
        _settings(),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda request: _fake_provider(request, provider_calls))),
        model_run_recorder=SQLAlchemyModelRunRecorder(sessions),
        service_auth_settings=gateway_auth,
    )
    chat = _NativeChat(_settings(), provider, _Leases(), SQLChatMemoryOrchestrator(token_budget=512))
    native_store = RagChatJobNativeStore(sessions)
    service = RavenJobService(
        session_factory=sessions,
        adapter=SimpleNamespace(site=_SITE),
        global_queue_limit=8,
        owner_queue_limit=8,
        native_acceptor_factory=lambda: native_store,
        native_state_store_factory=lambda: NativeRavenConversationStateStore(sessions),
    )
    adapter = RavenNativeSourceAdapter(site=_SITE, resolver=_RavenResolver())
    lifecycle = RavenNativeJobLifecycle(source_adapter=adapter, job_service=service)
    source = lifecycle.resolve_question(
        access=StudentAccessContext(_OWNER, "student", ()), channel_id=_CHANNEL, message_id=_SOURCE
    )
    handler = NativeRavenJobGenerationHandler(
        session_factory=sessions,
        chat_service=chat,
        history_provider=_VerifiedHistory(source),
        native_store_factory=lambda: native_store,
        max_provider_rejections=1,
        max_pre_dispatch_elapsed_seconds=30,
    )
    delivery = _Delivery()
    dispatcher = RavenJobDispatcher(
        session_factory=sessions,
        chat_service=chat,
        delivery_client=delivery,
        settings=RavenJobRuntimeSettings(concurrency=1),
        native_worker_store_factory=lambda: native_store,
        native_generation_handler=handler,
        native_only=True,
    )
    app = FastAPI()
    app.state.raven_service_auth_settings = auth
    app.state.raven_service_auth_replay_store = _ReplayStore()
    app.state.raven_chat_settings = _settings()
    app.state.raven_job_service = service
    app.state.raven_native_persistence_enabled = True
    app.state.raven_native_job_lifecycle = lifecycle
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    install_raven_chat_routes(app)
    return app, key, dispatcher, delivery, provider, provider_calls, sessions


@pytest.mark.non_rag_mariadb
def test_signed_native_answer_flow_crosses_route_mariadb_worker_telemetry_and_receipt(migrated_native_schema, monkeypatch) -> None:
    """Component integration only: no real network, browser, Raven, or MedMo service."""

    import scr.integrations.raven_job_service as job_service

    app, key, dispatcher, delivery, provider, provider_calls, sessions = _app_and_runtime(migrated_native_schema)
    capture = _StageCapture()
    original_info = job_service.LOGGER.info

    def capture_worker_info(message, *args, **kwargs):
        rendered = message % args if args else str(message)
        if rendered.startswith("raven_job_stage "):
            capture.messages.append(rendered)
        return original_info(message, *args, **kwargs)

    monkeypatch.setattr(job_service.LOGGER, "info", capture_worker_info)
    try:
        body = (
            '{"owner_user_id":"synthetic.student@example.invalid","channel_id":"thread-native-flow",'
            '"question_message_id":"message-native-flow","source_revision":1,'
            '"question":"What is the synthetic answer?"}'
        ).encode("utf-8")
        headers = sign_http_request(
            ServiceAuthRequest(method="POST", scheme="http", authority="native-e2e.test", path="/v1/raven/jobs", query="", headers={}, body=body),
            key=key,
            owner_user_id=_OWNER,
            channel_id=_CHANNEL,
            nonce="e" * 24,
        )
        headers["content-type"] = "application/json"
        with TestClient(app, base_url="http://native-e2e.test") as client:
            accepted = client.post("/v1/raven/jobs", content=body, headers=headers)
        assert accepted.status_code == 202, accepted.json()
        accepted_payload = accepted.json()
        assert accepted_payload["status"] == "pending"
        assert accepted_payload["source_revision"] == 1

        assert asyncio.run(dispatcher.run_once()) is True  # real native generation + ModelRun persistence
        assert asyncio.run(dispatcher.run_once()) is True  # real receipt transaction
        assert len(provider_calls) == 1
        assert len(delivery.payloads) == 1

        with sessions() as session:
            job = session.get(RagChatJob, UUID(accepted_payload["job_id"]))
            assert job is not None
            assert (job.state, job.site, job.channel_id, job.source_revision) == ("delivered", _SITE, _CHANNEL, 1)
            assert job.raven_reply_message_id == accepted_payload["reply_message_id"]
            assert job.answer_content == _ANSWER
            assert job.accepted_at is not None and job.completed_at is not None and job.completed_at >= job.accepted_at
            runs = session.scalars(select(ModelRun).where(ModelRun.logical_request_id == str(job.id))).all()
            assert len(runs) == 1
            run = runs[0]
            # The provider fixture reports these counters; the persisted label
            # remains the production contract's explicit upstream provenance.
            assert (run.outcome, run.provider, run.usage_source) == ("succeeded", "gateway", "upstream_reported")
            assert (run.input_tokens, run.output_tokens, run.total_tokens) == (7, 5, 12)
            assert (run.raven_site, run.raven_channel_id, run.raven_triggering_message_id) == (_SITE, _CHANNEL, _SOURCE)
            assert (run.raven_source_revision, run.raven_answer_message_id) == (1, job.raven_reply_message_id)
            state = session.scalar(
                select(UserMemoryFact).where(
                    UserMemoryFact.record_type == "conversation_state",
                    UserMemoryFact.user_id == _OWNER,
                    UserMemoryFact.raven_site == _SITE,
                    UserMemoryFact.raven_channel_id == _CHANNEL,
                )
            )
            assert state is not None and state.summary_version == 0
            followups = session.scalars(
                select(RagChatJob).where(
                    RagChatJob.site == _SITE,
                    RagChatJob.channel_id == _CHANNEL,
                    RagChatJob.kind.in_(("title", "summary")),
                )
            ).all()
            assert len(followups) == 2
            assert {followup.kind for followup in followups} == {"title", "summary"}

        job_token = f"job_id={accepted_payload['job_id']}"
        own_stage_lines = [line for line in capture.messages if job_token in line]
        required_stages = {
            "claim": "claimed",
            "native_history": "completed",
            "native_memory_load": "completed",
            "native_memory_assemble": "completed",
            "native_model_call": "completed",
            "native_persist": "completed",
            "delivery_claim": "claimed",
            "delivery_callback": "completed",
            "delivery_receipt": "completed",
        }
        positions_by_stage = {
            stage: next(
                (
                    index
                    for index, line in enumerate(own_stage_lines)
                    if f"stage={stage} " in line and f"outcome={outcome}" in line
                ),
                None,
            )
            for stage, outcome in required_stages.items()
        }
        assert all(position is not None for position in positions_by_stage.values()), own_stage_lines
        positions = [positions_by_stage[stage] for stage in required_stages]
        assert positions == sorted(positions)
        duration_values = [int(value) for line in own_stage_lines for value in re.findall(r"duration_ms=(\d+)", line)]
        assert len(duration_values) == len(own_stage_lines)
        assert all(value >= 0 for value in duration_values)

    finally:
        asyncio.run(provider.close())
