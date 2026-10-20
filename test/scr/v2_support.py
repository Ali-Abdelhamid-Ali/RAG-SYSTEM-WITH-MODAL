"""Offline SQL-backed v2 world; test capabilities never leave this process."""
from __future__ import annotations

import secrets
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from contracts.assistant_v2.models import (
    AcademicTuple,
    Binding,
    CatalogEvent,
    CatalogVersion,
    CompleteEvent,
    ControlRequest,
    Decision,
    DecisionEvent,
    Deployment,
    JobEnvelope,
    Receipt,
    ReceiptEvent,
    ScopeSnapshot,
    StagePermit,
    SubmitEvent,
    Tombstone,
    TombstoneEvent,
    VersionPins,
)
from contracts.assistant_v2.rules import canonical_json, idempotency_key, sha256
from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.models.assistant_v2 import Base, Checkpoint, Dependency, DerivativeText, Permit, Result
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryNode, RagLibraryResource, RagLibraryVersion
from scr.exchange.library import LibraryPush
from scr.exchange.results import SqlResultSealer
from scr.exchange.service import ExchangeService, event_identity
from scr.main import create_app
from scr.runner.prompt import TEMPLATE_DIGEST, TEMPLATE_VERSION
from scr.shared.service_auth import ServiceAuthRequest, ServiceAuthSettings, ServiceKey, ServicePrincipal, ServicePurpose, sign_http_request


class Replay:
    def __init__(self):
        self.seen = set()
    async def consume(self, *, key, ttl_seconds):
        if key in self.seen:
            return False
        self.seen.add(key)
        return True


def now_ms():
    return int(datetime.now(UTC).timestamp() * 1000)


def binding(**changes):
    return Binding(site="university.test", owner_pseudonym="owner-a", channel_id="channel-a",
                   source_id="source-a", source_revision=1, job_id="job-a", **changes) if not changes else Binding.model_validate({**binding().model_dump(), **changes})


def academic(**changes):
    values = dict(kind="academic", site="university.test", resource_id="resource-a", resource_version=1,
                  course_id="course-a", lesson_id="lesson-a", placement_id="placement-a", semester_id="semester-a")
    return AcademicTuple(**{**values, **changes})


def envelope(**changes):
    values = dict(binding=binding(), question="TEST question canary", question_digest=sha256(b"TEST question canary"), course_id="course-a",
                  scope=ScopeSnapshot(contract="lms-access-v1", policy_version="policy-a", checked_at_ms=now_ms(), allowed=[academic()]),
                  deadline_ms=now_ms() + 60_000)
    return JobEnvelope(**{**values, **changes})


def event_for(value, purpose="jobs", event_id=None):
    if isinstance(value, JobEnvelope):
        cls, name, key = SubmitEvent, "submit", "job"
    elif isinstance(value, Decision):
        cls, name, key = DecisionEvent, "decision", "decision"
    elif isinstance(value, Receipt):
        cls, name, key = ReceiptEvent, "receipt", "receipt"
    elif isinstance(value, CatalogVersion):
        cls, name, key = CatalogEvent, "catalog", "catalog"
    elif isinstance(value, Tombstone):
        cls, name, key = TombstoneEvent, "tombstone", "tombstone"
    else:
        cls, name, key = CompleteEvent, "upload-complete", "upload"
    temporary = cls(event_id=event_id or secrets.token_hex(12), idempotency_key="0" * 64, **{key: value})
    identity, revision = event_identity(temporary)
    return temporary.model_copy(update={"idempotency_key": idempotency_key(site="university.test", purpose=purpose, event_type=name, identity=identity, revision=revision)})


def request(events=(), purpose="jobs", cursor=None, nonce=None):
    return ControlRequest(contract="assistant-v2", site="university.test", purpose=purpose,
                          poll_nonce=nonce or secrets.token_hex(16), cursor=cursor, events=list(events))


def pins():
    return VersionPins(model_digest="1" * 64, tokenizer_digest="2" * 64, image_digest="3" * 64,
        template_version=TEMPLATE_VERSION, template_digest=TEMPLATE_DIGEST, policy_version="policy-a", policy_digest="5" * 64,
        embedding_digest="6" * 64, reranker_digest="7" * 64)


def deployment():
    return Deployment(workspace_id="TEST-university", app_id="TEST-app", deployment_id="TEST-deployment",
        compute_region="TEST-region", routing_region="TEST-region", data_class="TEST-approved", approval_version="TEST-approval")


class World:
    def __init__(self, database_url=None):
        # Polling and generation use concurrent Sessions. A StaticPool shares
        # one SQLite connection, so either thread can commit/roll back the
        # other's transaction. Keep a separate database per World and let the
        # file-backed pool give concurrent transactions separate connections.
        self._database_directory = TemporaryDirectory(prefix="assistant-v2-test-") if database_url is None else None
        if self._database_directory is not None:
            database_url = "sqlite:///" + str(Path(self._database_directory.name) / "world.sqlite")
        self.engine = create_engine(database_url, connect_args={"check_same_thread": False}, hide_parameters=True)
        tables = [RagChatJob.__table__, RagLibraryNode.__table__, RagLibraryResource.__table__, RagLibraryVersion.__table__, RagLibraryJob.__table__,
                  Checkpoint.__table__, Permit.__table__, Result.__table__, Dependency.__table__, DerivativeText.__table__]
        from scr.DB.models.assistant_v2 import EncryptedChunkRow, TombstoneRow, TupleCatalogRow, WriterSlotRow
        tables.extend([TombstoneRow.__table__, TupleCatalogRow.__table__, WriterSlotRow.__table__, EncryptedChunkRow.__table__])
        Base.metadata.create_all(self.engine, tables=tables)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)
        self.keys = {p: ServiceKey("TEST-" + p.value, p, "university.test", secrets.token_bytes(32)) for p in (ServicePurpose.JOBS, ServicePurpose.CHAT_METADATA, ServicePurpose.LIBRARY_ADMIN, ServicePurpose.RESULT_WRITE)}
        self.auth = ServiceAuthSettings(mode="signed", environment="production", authority="rag.test", keys=tuple(k for p, k in self.keys.items() if p != ServicePurpose.RESULT_WRITE), replay_redis_url="redis://replay.test/0")
        self.response_auth = ServiceAuthSettings(mode="signed", environment="production", authority="rag.test", keys=(self.keys[ServicePurpose.RESULT_WRITE],), replay_redis_url="redis://response-replay.test/0")
        self.replay = Replay()
        self.vault_key = secrets.token_bytes(32)
        self.file_key = secrets.token_bytes(32)
        self.library = LibraryPush(self.sessions, key_lookup=lambda site, key_id=None: ("TEST-files", self.file_key))
        self.exchange = ExchangeService(self.sessions, cursor_key=secrets.token_bytes(32), library=self.library)
        self.sealer = SqlResultSealer(self.sessions, lambda site: ("TEST-vault", self.vault_key))
        self.app = create_app(exchange=self.exchange, library=self.library, auth_settings=self.auth, replay_store=self.replay, response_settings=self.response_auth)
        self.client = TestClient(self.app, base_url="https://rag.test", raise_server_exceptions=False)

    def principal(self, purpose="jobs", owner="owner-a", channel="channel-a"):
        if purpose == "library-admin":
            owner, channel = None, None
        return ServicePrincipal("TEST-" + purpose, ServicePurpose(purpose), "university.test", owner, channel)

    def clear_rate(self):
        with self.sessions.begin() as session:
            for row in session.scalars(select(RagChatJob).where(RagChatJob.record_kind == "site")):
                row.envelope_json = {}

    def exchange_direct(self, payload, *, owner="owner-a", channel="channel-a"):
        self.clear_rate()
        return self.exchange.exchange(payload, principal=self.principal(payload.purpose, owner, channel), request_body=canonical_json(payload.model_dump(mode="json")))

    def send(self, payload, *, owner="owner-a", channel="channel-a", raw=None, key_purpose=None, nonce=None, headers=None):
        body = raw if raw is not None else canonical_json(payload.model_dump(mode="json"))
        purpose = ServicePurpose(key_purpose or payload.purpose)
        if purpose == ServicePurpose.LIBRARY_ADMIN:
            owner, channel = None, None
        facts = ServiceAuthRequest("POST", "https", "rag.test", "/v2/bridge/control", "", {}, body)
        signed = sign_http_request(facts, key=self.keys[purpose], owner_user_id=owner, channel_id=channel, nonce=nonce or payload.poll_nonce)
        return self.client.post(facts.path, content=body, headers={**signed, "Content-Type": "application/json", **(headers or {})})

    def accept(self, job=None):
        payload = request([event_for(job or envelope())])
        ack = self.exchange_direct(payload).acks[0]
        assert ack.outcome == "accepted", ack
        with self.sessions.begin() as session:
            return RagChatJobRepository(session).claim_next_generation()

    def allow(self, cp, *, issued=None, permit_id=None):
        issued = issued or now_ms()
        permit = StagePermit(contract="assistant-v2", permit_id=permit_id or secrets.token_hex(12), checkpoint_id=cp.checkpoint_id,
            binding=cp.binding, stage=cp.stage, dependency_hash=cp.dependency_hash, policy_version="policy-a", issued_at_ms=issued,
            start_before_ms=issued+1000, consumer="gateway" if cp.stage == "generation" else "runner")
        decision = Decision(checkpoint_id=cp.checkpoint_id, binding=cp.binding, stage=cp.stage, dependency_hash=cp.dependency_hash, outcome="allow", permit=permit)
        with self.sessions.begin() as session:
            from scr.permits.service import PermitService
            PermitService.decide(session, decision)
        return permit
