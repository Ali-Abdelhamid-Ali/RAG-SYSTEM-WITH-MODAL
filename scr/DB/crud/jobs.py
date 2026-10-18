"""Short SQL transactions for the v2 ledger, leases and immutable binding.

No network or generation runs while a Session is held. Existing lease_fence
and generation_started_at keep crashed pre-start claims recoverable while an
ambiguous started generation is quarantined instead of dispatched twice.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, delete, exists, func, or_, select, text, tuple_
from sqlalchemy.exc import IntegrityError

from contracts.assistant_v2.models import Binding, ErrorCode, JobEnvelope
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, sha256
from scr.DB.models.assistant_v2 import Checkpoint, Dependency, Permit, Result
from scr.DB.models.rag_chat_job import RagChatJob
from scr.shared.assistant_v2 import stable_id


def at(milliseconds: int) -> datetime:
    return datetime(1970, 1, 1) + timedelta(milliseconds=milliseconds)


def millis(value: datetime) -> int:
    normalized = value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value
    elapsed = normalized - datetime(1970, 1, 1)
    return (elapsed.days * 86_400 + elapsed.seconds) * 1000 + elapsed.microseconds // 1000


def db_now(session) -> datetime:
    # Use the authoritative DB clock, never a caller-supplied permit clock.
    if session.bind.dialect.name in {"mysql", "mariadb"}:
        return session.scalar(text("SELECT UTC_TIMESTAMP(3)"))
    # SQLite is an offline test adapter (not a supported production database).
    return datetime.now(UTC).replace(tzinfo=None)


def record(*, kind: str, identity: str, site: str, owner="_", channel="_", **kwargs):
    key = sha256(canonical_json(["assistant-v2", kind, site, identity]))
    return RagChatJob(id=UUID(stable_id(kind, site, identity)), job_key=key,
                      kind="answer" if kind == "job" else "ledger", record_kind=kind,
                      site=site, owner_user_id=owner, channel_id=channel, question_message_id=identity,
                      v2_site=site, v2_owner=owner, v2_channel=channel, state="pending", **kwargs)


def lock_record(session, *, kind: str, identity: str, site: str, owner="_", channel="_"):
    identifier = UUID(stable_id(kind, site, identity))
    row = session.scalar(select(RagChatJob).where(RagChatJob.id == identifier).with_for_update())
    if row is None:
        try:
            with session.begin_nested():
                row = record(kind=kind, identity=identity, site=site, owner=owner, channel=channel,
                             stream_sequence=0, stream_generation=uuid4().hex)
                session.add(row)
                session.flush()
        except IntegrityError:
            row = session.scalar(select(RagChatJob).where(RagChatJob.id == identifier).with_for_update())
    return row


def stream_record(session, site, owner, channel):
    row = lock_record(session, kind="stream", identity=sha256(canonical_json([owner, channel])),
                      site=site, owner=owner or "_", channel=channel or "_")
    if row.stream_generation is None:
        row.stream_generation = uuid4().hex
    return row


def bound_job(session, binding: Binding, *, lock=True):
    query = select(RagChatJob).where(RagChatJob.v2_site == binding.site,
                                     RagChatJob.wire_job_id == binding.job_id, RagChatJob.record_kind == "job")
    row = session.scalar(query.with_for_update() if lock else query)
    if row is None or (row.v2_owner, row.v2_channel, row.question_message_id, row.source_revision) != (
        binding.owner_pseudonym, binding.channel_id, binding.source_id, binding.source_revision
    ):
        raise ContractRefusal(ErrorCode.NOT_AUTHORIZED)
    return row


def binding_fields(binding):
    return dict(site=binding.site, job_id=binding.job_id, source_revision=binding.source_revision,
                owner_pseudonym=binding.owner_pseudonym, channel_id=binding.channel_id)


@dataclass(frozen=True)
class ClaimedRagChatJob:
    envelope: JobEnvelope
    fence: int


class JobLeaseLost(ContractRefusal):
    def __init__(self):
        super().__init__(ErrorCode.UNAVAILABLE)


class RagChatJobRepository:
    def __init__(self, session):
        self.session = session

    def accept(self, envelope: JobEnvelope, *, global_limit=1000, owner_limit=10):
        session = self.session
        now = db_now(session)
        if envelope.deadline_ms <= millis(now):
            raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
        b = envelope.binding
        # Caller holds the per-site admission/ledger lock, serializing capacity
        # and source-version acceptance with every exchange for this site.
        existing = session.scalar(select(RagChatJob).where(
            RagChatJob.v2_site == b.site, RagChatJob.wire_job_id == b.job_id).with_for_update())
        payload = envelope.model_dump(mode="json")
        if existing is not None:
            bound_job(session, b)
            if existing.envelope_json != payload:
                raise ContractRefusal(ErrorCode.IDEMPOTENCY_CONFLICT)
            return existing
        source_jobs = session.scalars(select(RagChatJob).where(
            RagChatJob.record_kind == "job", RagChatJob.v2_site == b.site,
            RagChatJob.question_message_id == b.source_id).with_for_update()).all()
        for old in source_jobs:
            if (old.v2_owner, old.v2_channel) != (b.owner_pseudonym, b.channel_id):
                raise ContractRefusal(ErrorCode.NOT_AUTHORIZED)
            if old.source_revision >= b.source_revision:
                raise ContractRefusal(ErrorCode.STALE_REVISION)
        active = ("pending", "processing", "waiting", "generating", "generated", "uncertain")
        count = session.scalar(select(func.count()).select_from(RagChatJob).where(
            RagChatJob.record_kind == "job", RagChatJob.v2_site == b.site, RagChatJob.state.in_(active)))
        owned = session.scalar(select(func.count()).select_from(RagChatJob).where(
            RagChatJob.record_kind == "job", RagChatJob.v2_site == b.site,
            RagChatJob.v2_owner == b.owner_pseudonym, RagChatJob.state.in_(active)))
        if count >= global_limit or owned >= owner_limit:
            raise ContractRefusal(ErrorCode.BUDGET_EXCEEDED)
        for old in source_jobs:
            old.state = "cancelled"
            old.lease_fence += 1
            for cp in session.scalars(select(Checkpoint).where(Checkpoint.site == b.site, Checkpoint.job_id == old.wire_job_id)):
                cp.state = "cancelled"
        row = record(kind="job", identity=b.job_id, site=b.site, owner=b.owner_pseudonym, channel=b.channel_id,
                     wire_job_id=b.job_id, source_revision=b.source_revision, envelope_json=payload,
                     question_digest=envelope.question_digest, deadline_at=at(envelope.deadline_ms),
                     expires_at=now + timedelta(days=30))
        row.question_message_id = b.source_id
        session.add(row)
        session.flush()
        return row

    def claim_next_generation(self, *, lease_seconds=30):
        if not 0 < lease_seconds <= 30:
            raise ValueError("invalid_lease")
        session = self.session
        now = db_now(session)
        # Any operation which may have reached a provider is never auto-retried.
        for lost in session.scalars(select(RagChatJob).where(
            RagChatJob.record_kind == "job", RagChatJob.state == "generating", RagChatJob.lease_expires_at <= now
        ).with_for_update(skip_locked=True)):
            lost.state = "uncertain"
            lost.lease_fence += 1
        row = session.scalar(select(RagChatJob).where(
            RagChatJob.record_kind == "job", RagChatJob.deadline_at > now, RagChatJob.expires_at > now,
            or_(and_(RagChatJob.state == "pending", RagChatJob.generation_started_at.is_(None)), and_(RagChatJob.state.in_(("processing", "waiting")),
                RagChatJob.generation_started_at.is_(None), RagChatJob.lease_expires_at <= now))
        ).order_by(RagChatJob.accepted_at, RagChatJob.id).with_for_update(skip_locked=True).limit(1))
        if row is None:
            return None
        row.state = "processing"
        row.attempts += 1
        row.lease_fence += 1
        row.lease_expires_at = now + timedelta(seconds=lease_seconds)
        row.first_pre_dispatch_at = row.first_pre_dispatch_at or now
        # Cancel older unconsumed checkpoints on a recovered claim.
        for cp in session.scalars(select(Checkpoint).where(Checkpoint.site == row.v2_site, Checkpoint.job_id == row.wire_job_id)):
            if cp.state in ("pending", "allowed"):
                cp.state = "cancelled"
        return ClaimedRagChatJob(JobEnvelope.model_validate(row.envelope_json), row.lease_fence)

    def fenced(self, binding, fence, *, allow_generated=False):
        row = bound_job(self.session, binding)
        now = db_now(self.session)
        if row.lease_fence != fence or row.state not in ({"processing", "waiting", "generating", "generated"} if allow_generated else {"processing", "waiting", "generating"}):
            raise JobLeaseLost()
        if row.lease_expires_at is None or row.lease_expires_at <= now or row.deadline_at <= now or row.expires_at <= now:
            raise JobLeaseLost()
        return row

    def expire(self):
        session = self.session
        now = db_now(session)
        for row in session.scalars(select(RagChatJob).where(RagChatJob.record_kind == "job",
            RagChatJob.state.in_(("pending", "processing", "waiting")), RagChatJob.deadline_at <= now)
            .with_for_update(skip_locked=True).limit(100)):
            row.state = "expired"
            row.lease_fence += 1
        for row in session.scalars(select(RagChatJob).where(
            or_(RagChatJob.record_kind == "job", RagChatJob.record_kind.is_(None)), RagChatJob.expires_at <= now,
            or_(RagChatJob.envelope_json.is_not(None), RagChatJob.question.is_not(None),
                RagChatJob.answer_content.is_not(None), RagChatJob.rag_library_selection_json.is_not(None)))
            .with_for_update(skip_locked=True).limit(100)):
            row.envelope_json = None
            row.question = None
            row.answer_content = None
            row.rag_library_selection_json = None
            row.state = "expired"
            row.lease_fence += 1
        # Keep only minimal binding/receipt metadata for anti-resurrection.
        # Expired ciphertext AND manifest evidence are destroyed in batches.
        for result in session.scalars(select(Result).where(Result.expires_at <= now, Result.state != "expired")
            .with_for_update(skip_locked=True).limit(100)):
            result.ciphertext = b""
            result.manifest_json = {}
            result.state = "expired"
        self._delete_expired(Dependency, Dependency.expires_at <= now)
        self._delete_expired(Permit, Permit.start_before <= now - timedelta(days=30))
        self._delete_expired(Checkpoint, Checkpoint.deadline_at <= now - timedelta(days=30), ~exists(
            select(Permit.permit_id).where(Permit.site == Checkpoint.site, Permit.checkpoint_id == Checkpoint.checkpoint_id)))

    def _delete_expired(self, model, *criteria):
        columns = tuple(model.__table__.primary_key.columns)
        keys = [tuple(row) for row in self.session.execute(select(*columns).where(*criteria)
            .with_for_update(skip_locked=True).limit(1000))]
        if keys:
            self.session.execute(delete(model).where(tuple_(*columns).in_(keys)).execution_options(synchronize_session=False))
