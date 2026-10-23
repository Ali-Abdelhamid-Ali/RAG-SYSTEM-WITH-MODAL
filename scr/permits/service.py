"""SQL-backed native checkpoint decisions and authoritative permit consumption."""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import and_, exists, or_, select, text, update

from contracts.assistant_v2.models import PERMIT_CLOCK_SKEW_MS, CheckpointRequest, Decision, ErrorCode, PromptDependency, PromptManifest, StagePermit
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, dependency_hash, sha256, validate_start
from scr.DB.crud.jobs import RagChatJobRepository, at, binding_fields, bound_job, db_now, millis, record, stream_record
from scr.DB.models.assistant_v2 import Checkpoint, Permit
from scr.DB.models.permit_window import validate_permit_schema
from scr.DB.models.rag_chat_job import RagChatJob
from scr.shared.assistant_v2 import stable_id

# Minute scheduler watchdog + 5s transport margin; healthy pumps normally
# advance every 1s (12s work budget). Never reset the signed job deadline.
CHECKPOINT_WAIT_MS = 65_000
CHECKPOINT_LEASE_SECONDS = 30
CHECKPOINT_RENEW_BEFORE_SECONDS = 10
TERMINAL_JOBS = frozenset({'failed', 'unavailable', 'cancelled', 'expired', 'uncertain'})


class PolicyVersionMismatch(ContractRefusal):
    """Local diagnostic only; the wire refusal retains its closed error code."""

    def __init__(self, *, native_version, backend_version):
        super().__init__(ErrorCode.PURPOSE_DENIED)
        self.args = (f"policy_version_mismatch native_policy_version={native_version} "
                     f"backend_policy_version={backend_version}",)


def checkpoint_wire(row, binding, manifest=None):
    return CheckpointRequest(event_id=row.event_id, checkpoint_id=row.checkpoint_id, binding=binding,
                             stage=row.stage, dependency_hash=row.dependency_hash,
                             dependencies=[PromptDependency.model_validate(d) for d in row.dependencies_json],
                             requested_at_ms=millis(row.created_at), deadline_ms=millis(row.deadline_at), manifest=manifest)


def permit_wire(row, binding):
    return StagePermit(contract="assistant-v2", permit_id=row.permit_id, checkpoint_id=row.checkpoint_id,
                       binding=binding, stage=row.stage, dependency_hash=row.dependency_hash,
                       policy_version=row.policy_version, consumer=row.consumer,
                       issued_at_ms=millis(row.issued_at), start_before_ms=millis(row.start_before))


class PermitService:
    """Implements contracts.assistant_v2.ports.PermitConsumer.

    The gateway injects this authoritative consumer at actual admitted start.
    The caller's now_ms is diagnostic only; the transaction uses DB UTC.
    """
    def __init__(self, session_factory):
        self.sessions = session_factory
        with self.sessions() as session:
            validate_permit_schema(session.connection())

    @staticmethod
    def void_terminal(session, job):
        """Caller holds the job lock, shared with decide/consume. No grant issued.

        Keep consumed permits as historical evidence. Unstarted checkpoints get
        one immutable, content-free ledger decision in the same transaction.
        A terminal generation still needs independent drain proof for deletion.
        """
        now = db_now(session)
        expired = job.deadline_at <= now or job.expires_at <= now
        if job.state not in TERMINAL_JOBS:
            if not expired or job.state not in {'pending', 'processing', 'waiting', 'generating'}:
                return []
            job.state = 'uncertain' if job.generation_started_at else 'expired'
            job.failure_kind = ErrorCode.DEADLINE_EXCEEDED.value
            job.lease_fence += 1
        rows = session.scalars(select(Checkpoint).where(Checkpoint.site == job.v2_site,
            Checkpoint.job_id == job.wire_job_id, Checkpoint.state.in_(('pending', 'allowed', 'cancelled')),
            ~exists(select(Permit.permit_id).where(Permit.site == Checkpoint.site,
                Permit.checkpoint_id == Checkpoint.checkpoint_id, Permit.consumed_at.is_not(None))))
            .order_by(Checkpoint.checkpoint_id).with_for_update()).all()
        for cp in rows:
            cp.state, cp.decided_at, cp.refusal_code = 'voided', now, 'job_terminal'
            decision = dict(checkpoint_id=cp.checkpoint_id, job_id=cp.job_id, job_fence=cp.job_fence,
                stage=cp.stage, dependency_hash=cp.dependency_hash, outcome='void', reason='job_terminal',
                decided_at_ms=millis(now))
            session.add(record(kind='checkpoint-void', identity=cp.checkpoint_id, site=cp.site,
                owner=cp.owner_pseudonym, channel=cp.channel_id, ack_json=decision,
                payload_digest=sha256(canonical_json(decision)), expires_at=now + timedelta(days=30)))
        session.flush()
        return rows

    @staticmethod
    def reconcile_terminal(session, *, site=None, owner=None, channel=None):
        """Bounded recovery for pre-upgrade rows and a dispatcher lost mid-flight."""
        now = db_now(session)
        query = select(RagChatJob).where(RagChatJob.record_kind == 'job',
            or_(RagChatJob.state.in_(TERMINAL_JOBS), and_(RagChatJob.state.in_(('pending', 'processing', 'waiting', 'generating')),
                or_(RagChatJob.deadline_at <= now, RagChatJob.expires_at <= now))),
            exists(select(Checkpoint.checkpoint_id).where(Checkpoint.site == RagChatJob.v2_site,
                Checkpoint.job_id == RagChatJob.wire_job_id, Checkpoint.state.in_(('pending', 'allowed', 'cancelled')),
                ~exists(select(Permit.permit_id).where(Permit.site == Checkpoint.site,
                    Permit.checkpoint_id == Checkpoint.checkpoint_id, Permit.consumed_at.is_not(None))))))
        for column, value in ((RagChatJob.v2_site, site), (RagChatJob.v2_owner, owner), (RagChatJob.v2_channel, channel)):
            if value is not None:
                query = query.where(column == value)
        for job in session.scalars(query.order_by(RagChatJob.id).with_for_update(skip_locked=True).limit(100)):
            PermitService.void_terminal(session, job)

    def request(self, claim, *, stage, digest, dependencies, policy_version):
        b = claim.envelope.binding
        with self.sessions.begin() as session:
            job = RagChatJobRepository(session).fenced(b, claim.fence)
            now = db_now(session)
            job.lease_expires_at = min(job.deadline_at, job.expires_at, now + timedelta(seconds=CHECKPOINT_LEASE_SECONDS))
            if job.generation_started_at is not None:
                raise ContractRefusal(ErrorCode.PERMIT_USED)
            previous_stage = {"text-rerank": "scope", "generation": "text-rerank"}.get(stage)
            manifest = None
            if stage == "generation" and job.rag_library_selection_json:
                manifest = PromptManifest.model_validate_json(job.rag_library_selection_json)
                if manifest.dependencies != dependencies or dependency_hash(manifest) != digest or manifest.binding != b:
                    raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
                if manifest.answer_mode == "general":
                    if ((job.envelope_json or {}).get("general_answer_policy") != manifest.decision_policy_version
                            or (job.envelope_json or {}).get("course_id") != manifest.course_id):
                        raise ContractRefusal(ErrorCode.NOT_AUTHORIZED)
                    previous_stage = "scope"
                if manifest.decision_policy_version is None:
                    manifest = None
            if stage not in {"scope", "text-rerank", "generation"}:
                raise ContractRefusal(ErrorCode.PURPOSE_DENIED)
            if previous_stage and session.scalar(select(Permit).where(Permit.site == b.site, Permit.job_id == b.job_id,
                Permit.job_fence == claim.fence, Permit.stage == previous_stage, Permit.consumed_at.is_not(None))) is None:
                raise ContractRefusal(ErrorCode.PERMIT_USED)
            for old in session.scalars(select(Checkpoint).where(Checkpoint.site == b.site, Checkpoint.job_id == b.job_id,
                Checkpoint.job_fence == claim.fence, Checkpoint.stage == stage, Checkpoint.state.in_(("pending", "allowed")))):
                old.state = "cancelled"
            stream = stream_record(session, b.site, b.owner_pseudonym, b.channel_id)
            # A new request identity on each refresh; timestamps/permits never
            # get extended on retry. Sequence allocation shares the stream lock.
            stream.stream_sequence += 1
            identifier = stable_id("checkpoint", b.model_dump(mode="json"), claim.fence, stage, stream.stream_sequence)
            row = Checkpoint(**binding_fields(b), checkpoint_id=identifier, job_fence=claim.fence,
                             stage=stage, dependency_hash=digest, dependencies_json=[d.model_dump(mode="json") for d in dependencies],
                             policy_version=policy_version, state="pending", event_id=stable_id("checkpoint-event", identifier),
                             stream_sequence=stream.stream_sequence, created_at=now,
                             deadline_at=min(job.deadline_at, job.expires_at, now + timedelta(milliseconds=CHECKPOINT_WAIT_MS)))
            session.add(row)
            job.state = "waiting"
            session.flush()
            return checkpoint_wire(row, b, manifest)

    @staticmethod
    def decide(session, decision: Decision):
        b = decision.binding
        job = bound_job(session, b)
        now = db_now(session)
        cp = session.scalar(select(Checkpoint).where(Checkpoint.site == b.site, Checkpoint.checkpoint_id == decision.checkpoint_id).with_for_update())
        if cp is None or (cp.job_id, cp.source_revision, cp.owner_pseudonym, cp.channel_id, cp.stage, cp.dependency_hash) != (
            b.job_id, b.source_revision, b.owner_pseudonym, b.channel_id, decision.stage, decision.dependency_hash
        ):
            raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
        if cp.job_fence != job.lease_fence or job.state not in {"processing", "waiting"} or job.lease_expires_at <= now or job.deadline_at <= now:
            raise ContractRefusal(ErrorCode.STALE_REVISION)
        if cp.state != "pending":
            raise ContractRefusal(ErrorCode.PERMIT_USED)
        if cp.deadline_at <= now:
            raise ContractRefusal(ErrorCode.PERMIT_EXPIRED)
        cp.decided_at = now
        if decision.outcome == "deny":
            cp.state = "denied"
            cp.refusal_code = decision.code.value
            job.state = "failed"
            job.failure_kind = decision.code.value
            job.lease_fence += 1
            PermitService.void_terminal(session, job)
            return
        p = decision.permit
        if cp.stage == "generation" and job.rag_library_selection_digest != cp.dependency_hash:
            raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
        if p.policy_version != cp.policy_version:
            mismatch = PolicyVersionMismatch(native_version=p.policy_version, backend_version=cp.policy_version)
            logging.getLogger('rag.api').warning('%s', mismatch)
            raise mismatch
        if p.stage in {"delivery", "view"}:
            raise ContractRefusal(ErrorCode.PURPOSE_DENIED)
        # Accept bounded positive native/SQL skew into the ledger. The runner
        # waits for issued_at and consumption's SQL CAS still forbids early use.
        if p.issued_at_ms > millis(now) + PERMIT_CLOCK_SKEW_MS:
            raise ContractRefusal(ErrorCode.PERMIT_NOT_YET_VALID)
        validate_start(p, now_ms=max(millis(now), p.issued_at_ms), binding=b, stage=cp.stage, digest=cp.dependency_hash,
                       consumer="gateway" if cp.stage == "generation" else "runner", used=False)
        if at(p.start_before_ms) > min(job.deadline_at, cp.deadline_at):
            raise ContractRefusal(ErrorCode.PERMIT_EXPIRED)
        session.add(Permit(**binding_fields(b), permit_id=p.permit_id, checkpoint_id=p.checkpoint_id,
                           job_fence=job.lease_fence, stage=p.stage, dependency_hash=p.dependency_hash,
                           policy_version=p.policy_version, consumer=p.consumer,
                           issued_at=at(p.issued_at_ms), start_before=at(p.start_before_ms)))
        cp.state = "allowed"

    def lookup(self, checkpoint):
        with self.sessions.begin() as session:
            cp = session.get(Checkpoint, (checkpoint.binding.site, checkpoint.checkpoint_id))
            if cp is None:
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
            if cp.state == "denied":
                raise ContractRefusal(ErrorCode(cp.refusal_code))
            if cp.state in {"cancelled", "voided"}:
                raise ContractRefusal(ErrorCode.STALE_REVISION)
            if cp.deadline_at <= db_now(session):
                return None
            # Keep the same fenced waiter alive across a minute watchdog tick.
            # Only its current owner may renew, and an expired lease stays dead.
            job = RagChatJobRepository(session).fenced(checkpoint.binding, cp.job_fence)
            now = db_now(session)
            if job.lease_expires_at - now <= timedelta(seconds=CHECKPOINT_RENEW_BEFORE_SECONDS):
                job.lease_expires_at = min(job.deadline_at, job.expires_at, now + timedelta(seconds=CHECKPOINT_LEASE_SECONDS))
            if cp.state != "allowed":
                return None
            row = session.scalar(select(Permit).where(Permit.site == cp.site, Permit.checkpoint_id == cp.checkpoint_id))
            if row is None:
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
            return permit_wire(row, checkpoint.binding)

    def consume(self, permit: StagePermit, *, binding, stage, dependency_hash, now_ms=None):  # noqa: ARG002 -- SQL UTC is authoritative
        with self.sessions.begin() as session:
            job = bound_job(session, binding)
            row = session.scalar(select(Permit).where(Permit.site == binding.site, Permit.permit_id == permit.permit_id).with_for_update())
            if row is None:
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
            cp = session.get(Checkpoint, (binding.site, row.checkpoint_id))
            now = db_now(session)
            if permit != permit_wire(row, binding) or cp is None or cp.state != "allowed":
                raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
            if (row.job_id, row.source_revision, row.owner_pseudonym, row.channel_id) != (
                binding.job_id, binding.source_revision, binding.owner_pseudonym, binding.channel_id
            ) or row.job_fence != job.lease_fence:
                raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
            if job.state not in {"processing", "waiting"} or job.lease_expires_at <= now or job.deadline_at <= now or job.expires_at <= now:
                raise ContractRefusal(ErrorCode.STALE_REVISION)
            validate_start(permit_wire(row, binding), now_ms=millis(now), binding=binding, stage=stage,
                           digest=dependency_hash, consumer="gateway" if stage == "generation" else "runner", used=row.consumed_at is not None)
            # Admission is complete. The final check and single-use write
            # are one SQL CAS evaluated against CURRENT database time while
            # the immutable job binding/fence remains locked.
            clock = text("UTC_TIMESTAMP(3)") if session.bind.dialect.name in {"mysql", "mariadb"} else db_now(session)
            consumed = session.execute(update(Permit).where(
                Permit.site == binding.site, Permit.permit_id == permit.permit_id,
                Permit.job_id == binding.job_id, Permit.source_revision == binding.source_revision,
                Permit.owner_pseudonym == binding.owner_pseudonym, Permit.channel_id == binding.channel_id,
                Permit.job_fence == job.lease_fence, Permit.stage == stage,
                Permit.dependency_hash == dependency_hash, Permit.consumer == permit.consumer,
                Permit.consumed_at.is_(None), Permit.issued_at <= clock, Permit.start_before > clock,
            ).values(consumed_at=clock, consumption_id=stable_id("consume", permit.permit_id))
              .execution_options(synchronize_session=False))
            if consumed.rowcount != 1:
                raise ContractRefusal(ErrorCode.PERMIT_EXPIRED)
            job.state = "processing"
            if stage == "generation":
                job.state = "generating"
                job.generation_started_at = now
