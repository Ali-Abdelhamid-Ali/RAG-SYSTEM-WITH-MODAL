"""Durable event inbox and scoped poll responses, initiated only by Frappe."""
from __future__ import annotations

import hashlib
import hmac
from datetime import timedelta

from sqlalchemy import or_, select

from contracts.assistant_v2.models import CONTROL_BYTES, Binding, ControlResponse, ErrorCode, EventAck, JobStatus, PromptManifest
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, idempotency_key, sha256, validate_control_principal
from scr.DB.crud.jobs import RagChatJobRepository, db_now, lock_record, millis, record, stream_record
from scr.DB.models.assistant_v2 import Checkpoint, Permit, Result
from scr.DB.models.rag_chat_job import RagChatJob
from scr.exchange.results import receive_receipt, result_wire
from scr.permits.service import PermitService, checkpoint_wire
from scr.shared.assistant_v2 import stable_id


def event_identity(event):
    if event.type == "submit":
        return event.job.binding.source_id, event.job.binding.source_revision
    if event.type == "decision":
        return event.decision.checkpoint_id, event.decision.binding.source_revision
    if event.type == "receipt":
        return event.receipt.result_id, event.receipt.binding.source_revision
    if event.type == "catalog":
        return event.catalog.catalog_id, event.catalog.catalog_version
    if event.type == "tombstone":
        return event.tombstone.resource_id, event.tombstone.generation
    return event.upload.upload_id, event.upload.catalog_version


class ExchangeService:
    def __init__(self, session_factory, *, cursor_key: bytes, library=None):
        if len(cursor_key) < 32:
            raise ValueError("cursor_key_required")
        self.sessions = session_factory
        self.cursor_key = cursor_key
        self.library = library

    def _cursor(self, request, owner, channel, stream, sequence):
        generation = stream.stream_generation.replace("-", "")
        payload = [request.site, owner, channel, request.purpose, generation, sequence]
        mac = hmac.new(self.cursor_key, canonical_json(payload), hashlib.sha256).hexdigest()
        return f"{generation}.{sequence}.{mac}"

    def _validate_cursor(self, request, owner, channel, stream):
        if request.cursor is None:
            return
        try:
            generation, value, _mac = request.cursor.split(".")
            sequence = int(value)
            expected = self._cursor(request, owner, channel, stream, sequence)
            if generation != stream.stream_generation.replace("-", "") or not 0 <= sequence <= stream.stream_sequence or not hmac.compare_digest(request.cursor, expected):
                raise ValueError
        except ValueError as exc:
            raise ContractRefusal(ErrorCode.CURSOR_INVALID) from exc

    def exchange(self, request, *, principal, request_body):
        owner, channel = principal.owner_user_id, principal.channel_id
        validate_control_principal(request, site=principal.site, purpose=principal.purpose.value, owner=owner, channel=channel)
        # Check cursor and site rate BEFORE accepting events. Site lock also
        # serializes competing admission and file requests across API workers.
        with self.sessions.begin() as session:
            site = lock_record(session, kind="site", identity="admission", site=request.site)
            # Job -> checkpoint -> stream is also the permit/request lock order.
            PermitService.reconcile_terminal(session, site=request.site, owner=owner, channel=channel)
            stream = stream_record(session, request.site, owner, channel)
            self._validate_cursor(request, owner, channel, stream)
            now = millis(db_now(session))
            limits = dict(site.envelope_json or {})
            polls = [t for t in limits.get("polls", []) if t > now - 1000]
            if len(polls) >= 4:
                raise ContractRefusal(ErrorCode.BUDGET_EXCEEDED)
            site.envelope_json = {**limits, "polls": [*polls, now]}
        acks = [self._event(request, event) for event in request.events]
        with self.sessions.begin() as session:
            # Commit recovery outside decision savepoints: a late refused allow
            # must not roll back the terminal checkpoint's durable void.
            PermitService.reconcile_terminal(session, site=request.site, owner=owner, channel=channel)
            stream = stream_record(session, request.site, owner, channel)
            now = db_now(session)
            pending = []
            if request.purpose != "library-admin":
                for cp in session.scalars(select(Checkpoint).where(Checkpoint.site == request.site,
                    Checkpoint.owner_pseudonym == owner, Checkpoint.channel_id == channel,
                    Checkpoint.state == "pending", Checkpoint.deadline_at > now).order_by(Checkpoint.stream_sequence).limit(26)):
                    job = session.scalar(select(RagChatJob).where(RagChatJob.v2_site == cp.site, RagChatJob.wire_job_id == cp.job_id))
                    if job is not None and job.envelope_json and cp.job_fence == job.lease_fence and job.state in {"waiting", "processing"}:
                        manifest = PromptManifest.model_validate_json(job.rag_library_selection_json) if cp.stage == "generation" and job.rag_library_selection_json else None
                        if manifest is not None and manifest.decision_policy_version is None:
                            manifest = None
                        pending.append((cp.stream_sequence, checkpoint_wire(cp, self._binding(job), manifest)))
                # Cursor acknowledgement does not acknowledge a Vault commit.
                # Unreceipted ciphertext always reappears with the SAME IDs.
                for result in session.scalars(select(Result).where(Result.site == request.site,
                    Result.owner_pseudonym == owner, Result.channel_id == channel, Result.state == "pending",
                    Result.expires_at > now).order_by(Result.stream_sequence).limit(26)):
                    job = session.scalar(select(RagChatJob).where(RagChatJob.v2_site == result.site, RagChatJob.wire_job_id == result.job_id))
                    if job is not None and job.state == "generated":
                        pending.append((result.stream_sequence, result_wire(result, self._binding(job))))
            events = []
            more = False
            response = ControlResponse(contract="assistant-v2", site=request.site, poll_nonce=request.poll_nonce,
                request_digest=sha256(request_body), cursor=self._cursor(request, owner, channel, stream, stream.stream_sequence),
                acks=acks, events=[], more=False)
            for _seq, event in sorted(pending, key=lambda pair: pair[0]):
                candidate = response.model_copy(update={"events": [*events, event], "more": True})
                if len(events) == 25 or len(canonical_json(candidate.model_dump(mode="json"))) > CONTROL_BYTES:
                    more = True
                    break
                events.append(event)
            # Failed/expired/uncertain jobs are observable as bounded ID/status
            # events. Never ship envelope/question in a status response.
            if request.purpose != "library-admin" and len(events) < 25:
                jobs = session.scalars(select(RagChatJob).where(RagChatJob.record_kind == "job",
                    RagChatJob.v2_site == request.site, RagChatJob.v2_owner == owner, RagChatJob.v2_channel == channel,
                    RagChatJob.state.in_(("pending", "processing", "waiting", "generating", "generated", "failed", "cancelled", "uncertain", "expired")))
                    .order_by(RagChatJob.accepted_at.desc()).limit(25)).all()
                for job in jobs:
                    modern = (job.envelope_json or {}).get("status_protocol") == "question-card-v1"
                    sequence = None
                    status = {"pending": "accepted", "uncertain": "deferred"}.get(job.state, job.state)
                    if job.state in {"processing", "waiting", "generating", "generated"}:
                        if not modern:
                            continue
                        consumed = session.scalar(select(Permit).where(Permit.site == job.v2_site,
                            Permit.job_id == job.wire_job_id, Permit.job_fence == job.lease_fence,
                            Permit.stage == "scope", Permit.consumed_at.is_not(None)))
                        status = "generating" if job.generation_started_at else "searching" if consumed else "accepted"
                    cold = modern and (job.envelope_json or {}).get('cold_start_budget_ms', 0) > 0
                    if cold and not job.generation_started_at and (job.ack_json or {}).get('cold_status') == 'warming' and job.state in {'processing', 'waiting'}:
                        status = 'warming'
                    if modern:
                        # Durable claim fence plus phase: duplicates are stable,
                        # a recovered attempt always supersedes the prior one.
                        phase = {"accepted": 1, "searching": 2, "generating": 3}.get(status, 4)
                        sequence = job.lease_fence * 10 + phase
                        if cold:
                            phase = {'accepted': 1, 'warming': 2, 'searching': 3, 'generating': 4}.get(status, 5)
                            # Each persisted cold transition advances the subphase;
                            # the claim fence dominates all phases of a retry.
                            sequence = job.lease_fence * 1_000_000 + (job.ack_json or {}).get('cold_phase', 0) * 10 + phase
                    event = JobStatus(event_id=(stable_id("cold-status", job.wire_job_id, sequence, status) if cold
                        else stable_id("status", job.wire_job_id, job.lease_fence, status)),
                        binding=self._binding(job), status=status, sequence=sequence,
                        code=ErrorCode(job.failure_kind) if job.failure_kind else None)
                    candidate = response.model_copy(update={"events": [*events, event]})
                    if len(events) == 25 or len(canonical_json(candidate.model_dump(mode="json"))) > CONTROL_BYTES:
                        more = True
                        break
                    events.append(event)
            return response.model_copy(update={"events": events, "more": more})

    @staticmethod
    def _binding(job):
        return Binding(site=job.v2_site, owner_pseudonym=job.v2_owner, channel_id=job.v2_channel,
                       source_id=job.question_message_id, source_revision=job.source_revision, job_id=job.wire_job_id)

    def _event(self, request, event):
        site, purpose = request.site, request.purpose
        digest = sha256(canonical_json(event.model_dump(mode="json")))
        ack_args = dict(event_id=event.event_id, idempotency_key=event.idempotency_key)
        with self.sessions.begin() as session:
            lock_record(session, kind="site", identity="admission", site=site)
            previous = session.scalar(select(RagChatJob).where(RagChatJob.record_kind == "event", RagChatJob.v2_site == site,
                RagChatJob.purpose == purpose, or_(RagChatJob.idempotency_key == event.idempotency_key, RagChatJob.event_id == event.event_id)).with_for_update())
            if previous is not None:
                if previous.payload_digest != digest:
                    return EventAck(**ack_args, outcome="refused", code=ErrorCode.IDEMPOTENCY_CONFLICT)
                previous.attempts += 1
                saved = EventAck.model_validate(previous.ack_json)
                return saved.model_copy(update={"outcome": "duplicate"}) if saved.outcome == "accepted" else saved
            identity, revision = event_identity(event)
            try:
                with session.begin_nested():
                    if event.idempotency_key != idempotency_key(site=site, purpose=purpose, event_type=event.type, identity=identity, revision=revision):
                        raise ContractRefusal(ErrorCode.IDEMPOTENCY_CONFLICT)
                    if event.type == "submit":
                        RagChatJobRepository(session).accept(event.job)
                    elif event.type == "decision":
                        PermitService.decide(session, event.decision)
                    elif event.type == "receipt":
                        receive_receipt(session, event.receipt)
                    elif self.library is not None:
                        self.library.event(session, site=site, event=event)
                    else:
                        raise ContractRefusal(ErrorCode.UNAVAILABLE)
                    session.flush()
                ack = EventAck(**ack_args, outcome="accepted")
            except ContractRefusal as error:
                ack = EventAck(**ack_args, outcome="refused", code=error.code)
            ledger = record(kind="event", identity=f"{purpose}:{event.idempotency_key}", site=site,
                            purpose=purpose, event_id=event.event_id, idempotency_key=event.idempotency_key,
                            payload_digest=digest, ack_json=ack.model_dump(mode="json"), expires_at=db_now(session) + timedelta(days=30))
            ledger.attempts = 1
            session.add(ledger)
            return ack
