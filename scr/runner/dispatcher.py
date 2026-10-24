"""Bounded A0 dispatcher. Fresh scope → text/rerank → generation checkpoints.

Gateway admission/consumption is WP5's responsibility at actual start. No
history/memory/image reloads, browser endpoints, fallback or native HTTP client.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from datetime import timedelta

from prometheus_client import Counter, Histogram

from contracts.assistant_v2.models import GENERAL_TEMPLATE_DIGEST, GENERAL_TEMPLATE_VERSION, CourseQuestionScope, ErrorCode, InferenceRequest, PromptDependency, PromptManifest, TupleFilter
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, dependency_hash, sha256, validate_inference_bytes
from scr.DB.crud.jobs import RagChatJobRepository, bound_job, db_now, millis
from scr.DB.models.assistant_v2 import Dependency, DerivativeText, Permit
from scr.exchange.library import require_index_ready
from scr.exchange.results import persist_result
from scr.permits.service import PermitService
from scr.runner.prompt import TEMPLATE_DIGEST, TEMPLATE_VERSION, assemble
from scr.shared.assistant_v2 import stable_id, stage_hash
from scr.trace_export import refuse_trace_configuration

# Exactly one new native decision on expiry; never extend saved allow bytes.
CHECKPOINT_REFRESH_LIMIT = 1
CHECKPOINT_POLL_SECONDS = .025

COLD_WAIT = Histogram('runner_cold_readiness_seconds', 'Time waiting before native generation authorization')
COLD_OUTCOME = Counter('runner_cold_dispatch_total', 'Closed cold dispatch outcomes', ('outcome',))


class Dispatcher:
    def __init__(self, session_factory, *, retrieval, text_store, gateway, pins, deployment, cold_dispatch_enabled=None):
        refuse_trace_configuration()
        flag = os.getenv('ASSISTANT_COLD_DISPATCH_ENABLED', 'false')
        if flag not in {'true', 'false'}:
            raise ValueError('invalid_cold_dispatch_flag')
        self.cold_dispatch_enabled = flag == 'true' if cold_dispatch_enabled is None else cold_dispatch_enabled
        if type(self.cold_dispatch_enabled) is not bool:
            raise ValueError('invalid_cold_dispatch_flag')
        if (pins.template_version, pins.template_digest) not in {(TEMPLATE_VERSION, TEMPLATE_DIGEST),
                (GENERAL_TEMPLATE_VERSION, GENERAL_TEMPLATE_DIGEST)}:
            raise ContractRefusal(ErrorCode.DEPLOYMENT_MISMATCH)
        self.sessions = session_factory
        self.retrieval, self.text_store, self.gateway = retrieval, text_store, gateway
        self.pins, self.deployment = pins, deployment
        self.permits = PermitService(session_factory)

    async def checkpoint(self, claim, *, stage, dependencies, digest):
        for _refresh in range(CHECKPOINT_REFRESH_LIMIT + 1):
            cp = self.permits.request(claim, stage=stage, digest=digest, dependencies=dependencies,
                                      policy_version=claim.envelope.scope.policy_version)
            while True:
                # Lookup first so a native revocation retains not_authorized,
                # rather than becoming a generic timeout at the boundary.
                permit = self.permits.lookup(cp)
                with self.sessions() as session:
                    now = millis(db_now(session))
                if now >= min(cp.deadline_ms, claim.envelope.deadline_ms):
                    break
                if permit is not None:
                    if now >= permit.start_before_ms:
                        break
                    if now >= permit.issued_at_ms:
                        return permit
                await asyncio.sleep(CHECKPOINT_POLL_SECONDS)
            if now >= claim.envelope.deadline_ms:
                break
        raise ContractRefusal(ErrorCode.PERMIT_EXPIRED)

    def _require_consumed(self, permit, claim):
        with self.sessions() as session:
            row = session.get(Permit, (permit.binding.site, permit.permit_id))
            if row is None or row.consumed_at is None or row.job_fence != claim.fence:
                raise ContractRefusal(ErrorCode.PERMIT_USED)

    def observe(self, claim, **values):
        """Persist only operation counters, including failed/partial attempts."""
        with self.sessions.begin() as session:
            job = RagChatJobRepository(session).fenced(claim.envelope.binding, claim.fence)
            job.ack_json = {**(job.ack_json or {}), **values}

    async def _bounded_call(self, claim, operation, *args, **kwargs):
        with self.sessions() as session:
            job = bound_job(session, claim.envelope.binding)
            now = db_now(session)
            deadline = min(job.lease_expires_at, job.deadline_at)
            remaining = (deadline - now).total_seconds()
        if remaining <= 0:
            raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
        # Timeout cannot cancel a provider send. A generation already marked
        # started becomes uncertain below and is never silently retried.
        return await asyncio.wait_for(asyncio.to_thread(operation, *args, **kwargs), timeout=remaining)

    async def ready_claim(self, claim):
        """Persist one bounded wait on the same job before any generation permit.

        The signed native envelope explicitly approves the extra budget. Its
        immutable original deadline is never rewritten or reset on recovery.
        SQL state remains processing/waiting so existing fencing and expiry
        continue to apply. No lease or transaction spans an HTTP operation.
        """
        budget = claim.envelope.cold_start_budget_ms
        if not budget:
            return claim
        if not self.cold_dispatch_enabled:
            raise ContractRefusal(ErrorCode.UNAVAILABLE)
        while True:
            with self.sessions.begin() as session:
                job = RagChatJobRepository(session).fenced(claim.envelope.binding, claim.fence)
                now = db_now(session)
                now_ms = millis(now)
                if job.generation_started_at is not None:
                    raise ContractRefusal(ErrorCode.PERMIT_USED)
                original_deadline = job.envelope_json['deadline_ms']
                saved = (job.ack_json or {}).get('cold_wait')
                if saved and now_ms >= saved['until_ms']:
                    COLD_OUTCOME.labels('budget_expired').inc()
                    raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
                # Renewal cannot resurrect an expired lease or exceed the
                # immutable cold budget / derivative retention ceiling.
                job.lease_expires_at = min(now + timedelta(seconds=30), job.deadline_at, job.expires_at)
            state = await self._bounded_call(claim, self.gateway.readiness, site=claim.envelope.binding.site)
            if state not in {'ready', 'warming'}:
                COLD_OUTCOME.labels('capacity_unavailable').inc()
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
            with self.sessions.begin() as session:
                job = RagChatJobRepository(session).fenced(claim.envelope.binding, claim.fence)
                now = db_now(session)
                now_ms = millis(now)
                original_deadline = job.envelope_json['deadline_ms']
                saved = (job.ack_json or {}).get('cold_wait')
                if saved and now_ms >= saved['until_ms']:
                    COLD_OUTCOME.labels('budget_expired').inc()
                    raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
                if state == 'ready':
                    elapsed = 0 if not saved else saved.get('waited_ms', 0)
                    if saved and (job.ack_json or {}).get('cold_status') == 'warming':
                        elapsed += now_ms - saved.get('active_since_ms', saved['started_ms'])
                        saved = {**saved, 'waited_ms': elapsed, 'active_since_ms': None}
                    effective = original_deadline + elapsed
                    job.deadline_at = min(job.expires_at, now + timedelta(milliseconds=effective - now_ms))
                    # Status projection must use this persisted phase rather
                    # than extending/recreating a native submission.
                    transitioned = saved and (job.ack_json or {}).get('cold_status') == 'warming'
                    phase = (job.ack_json or {}).get('cold_phase', 0) + int(bool(transitioned))
                    job.ack_json = {**(job.ack_json or {}), 'cold_status': 'ready',
                                    'cold_wait_ms': elapsed, 'cold_phase': phase}
                    if saved:
                        job.ack_json = {**job.ack_json, 'cold_wait': saved}
                    COLD_WAIT.observe(elapsed / 1000)
                    COLD_OUTCOME.labels('ready').inc()
                    return replace(claim, envelope=claim.envelope.model_copy(update={'deadline_ms': millis(job.deadline_at)}))
                if saved is None:
                    saved = {'started_ms': now_ms, 'until_ms': min(now_ms + budget,
                        original_deadline + budget, millis(job.expires_at)),
                        'active_since_ms': now_ms, 'waited_ms': 0}
                    COLD_OUTCOME.labels('warming').inc()
                elif (job.ack_json or {}).get('cold_status') != 'warming':
                    saved = {**saved, 'active_since_ms': now_ms}
                job.deadline_at = min(job.expires_at,
                    now + timedelta(milliseconds=original_deadline + budget - now_ms))
                transitioned = (job.ack_json or {}).get('cold_status') != 'warming'
                phase = (job.ack_json or {}).get('cold_phase', 0) + int(transitioned)
                job.ack_json = {**(job.ack_json or {}), 'cold_wait': saved, 'cold_status': 'warming', 'cold_phase': phase}
                delay = min(5, (saved['until_ms'] - now_ms) / 1000)
            await asyncio.sleep(max(0, delay))

    async def run_once(self):
        with self.sessions.begin() as session:
            RagChatJobRepository(session).expire()
            claim = RagChatJobRepository(session).claim_next_generation()
            self.permits.reconcile_terminal(session)
        if claim is None:
            return False
        b, envelope = claim.envelope.binding, claim.envelope
        try:
            claim = await self.ready_claim(claim)
            envelope = claim.envelope
            self.observe(claim, text_reads=0, rerank_requests=0, search_completed=False,
                search_started=False, general_fallback_requests=0,
                retrieval_manifest_sha256=getattr(self.retrieval, 'manifest_sha256', None))
            # Native policy identity is independent of generation deployment or
            # mode. Fresh checkpoints still refuse a stale native snapshot.
            pins = self.pins.model_copy(update={"policy_version": envelope.scope.policy_version})
            # Envelope scope is provenance only. The native worker must confirm
            # this whole tuple set with current primary reads after our claim.
            question = PromptDependency(dependency_id=b.source_id, kind="question", digest=envelope.question_digest, version=b.source_revision)
            course_only = isinstance(envelope.scope, CourseQuestionScope)
            tuples = [] if course_only else envelope.scope.allowed
            scope_deps = [question] if course_only else [PromptDependency(dependency_id=t.resource_id,
                kind="chunk", digest=sha256(canonical_json(t.model_dump(mode="json"))), version=t.resource_version,
                resource=t) for t in tuples]
            scope_hash = stage_hash(b, "scope", pins.policy_version, scope_deps)
            scope_permit = await self.checkpoint(claim, stage="scope", dependencies=scope_deps, digest=scope_hash)
            self.permits.consume(scope_permit, binding=b, stage="scope", dependency_hash=scope_hash, now_ms=0)
            scope = None if course_only else TupleFilter(site=b.site, owner_pseudonym=b.owner_pseudonym, any_of=tuples)
            # None/errors are not a successful empty search. Only an actual
            # empty result can enter the negotiated no-evidence policy.
            if not course_only:
                self.observe(claim, search_started=True)
            candidates = [] if course_only else await self._bounded_call(claim, self.retrieval.search, question=envelope.question, scope=scope)
            if not isinstance(candidates, list) or len(candidates) > 99 or len({c.dependency_id for c in candidates}) != len(candidates):
                raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
            if any(c.kind not in {"chunk", "neighbor"} or c.resource not in scope.any_of or c.derived_from for c in candidates):
                raise ContractRefusal(ErrorCode.NOT_AUTHORIZED)
            self.observe(claim, search_completed=not course_only, catalog_complete=course_only,
                course_authorized=course_only, retrieved_resources=[c.resource.model_dump(mode='json') for c in candidates])
            mode, reason = "grounded", None
            if not candidates:
                if envelope.general_answer_policy is None:
                    raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
                if not course_only:
                    require_index_ready(self.sessions, scope)
                mode, reason = "general", "course_no_resources" if course_only else "search_no_evidence"
            # The native no-evidence decision selects the exact template before
            # freezing the manifest/hash and requesting the generation permit.
            pins = pins.model_copy(update={"template_version": GENERAL_TEMPLATE_VERSION if mode == "general" else TEMPLATE_VERSION,
                "template_digest": GENERAL_TEMPLATE_DIGEST if mode == "general" else TEMPLATE_DIGEST})
            dependencies = [question, *sorted(candidates, key=lambda d: d.dependency_id)]
            manifest = PromptManifest(contract="assistant-v2", binding=b, dependencies=dependencies,
                pins=pins, deployment=self.deployment, assembled_prompt_digest=envelope.question_digest,
                answer_mode=mode, no_evidence_reason=reason, decision_policy_version=envelope.general_answer_policy,
                course_id=envelope.course_id if envelope.general_answer_policy else None)
            texts, selected = {}, []
            if candidates:
                text_hash = stage_hash(b, "text-rerank", pins.policy_version, dependencies)
                text_permit = await self.checkpoint(claim, stage="text-rerank", dependencies=dependencies, digest=text_hash)
                self.observe(claim, text_reads=1)
                texts = await self._bounded_call(claim, self.text_store.read, permit=text_permit, manifest=manifest, scope=scope)
                self._require_consumed(text_permit, claim)
                if set(texts) != {c.dependency_id for c in candidates} or any(sha256(texts[c.dependency_id]) != c.digest for c in candidates):
                    raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
                self.observe(claim, rerank_requests=1)
                selected = await self._bounded_call(claim, self.retrieval.rerank, question=envelope.question, texts=texts)
                if not isinstance(selected, list) or len(selected) != len(set(selected)) or not set(selected).issubset(texts):
                    raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
                if not selected:
                    if envelope.general_answer_policy is None:
                        raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
                    require_index_ready(self.sessions, scope)
                    mode, reason = 'general', 'search_no_evidence'
                    candidates, texts, dependencies = [], {}, [question]
                    pins = pins.model_copy(update={'template_version': GENERAL_TEMPLATE_VERSION, 'template_digest': GENERAL_TEMPLATE_DIGEST})
                    manifest = manifest.model_copy(update={'dependencies': dependencies, 'pins': pins,
                        'answer_mode': mode, 'no_evidence_reason': reason})
            prompt = assemble(envelope.question, texts, selected, answer_mode=mode, template_version=pins.template_version)
            manifest = manifest.model_copy(update={"assembled_prompt_digest": sha256(prompt.encode())})
            digest = dependency_hash(manifest)
            with self.sessions.begin() as session:
                job = RagChatJobRepository(session).fenced(b, claim.fence)
                now = db_now(session)
                if job.rag_library_selection_digest is not None and job.rag_library_selection_digest != digest:
                    raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
                job.rag_library_selection_digest = digest
                job.rag_library_selection_json = canonical_json(manifest.model_dump(mode="json")).decode()
                job.ack_json = {**(job.ack_json or {}), 'retrieval_manifest_sha256': getattr(self.retrieval, 'manifest_sha256', None),
                    # Metadata only: the exact ranked subset included by assemble,
                    # never all retrieved/reranked inputs and never source text.
                    'prompt_evidence': {'prompt_digest': manifest.assembled_prompt_digest, 'source_ids': selected}}
                # WP4 must provide authoritative retention metadata. No default
                # expiry may extend a chunk by copying it into a new prompt.
                expiry_by_id = {}
                for candidate in candidates:
                    text_row = session.get(DerivativeText, (b.site, candidate.dependency_id, candidate.version))
                    if text_row is None or text_row.state != "active" or text_row.digest != candidate.digest or text_row.resource_json != candidate.resource.model_dump(mode="json"):
                        raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
                    expiry_by_id[candidate.dependency_id] = text_row.expires_at
                if set(expiry_by_id) != {c.dependency_id for c in candidates}:
                    raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
                for ordinal, dep in enumerate(dependencies):
                    expiry = min(job.expires_at, now + timedelta(days=30), expiry_by_id.get(dep.dependency_id, job.expires_at))
                    if expiry <= now:
                        raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
                    resource = dep.resource.model_dump(mode="json") if dep.resource else {}
                    session.add(Dependency(site=b.site, job_id=b.job_id, source_revision=b.source_revision,
                        dependency_hash=digest, dependency_id=dep.dependency_id, ordinal=ordinal, kind=dep.kind,
                        digest=dep.digest, dependency_version=dep.version, resource_kind=resource.get("kind"),
                        resource_id=resource.get("resource_id"), resource_version=resource.get("resource_version"),
                        owner_pseudonym=resource.get("owner_pseudonym"), course_id=resource.get("course_id"),
                        lesson_id=resource.get("lesson_id"), placement_id=resource.get("placement_id"),
                        semester_id=resource.get("semester_id"), derived_from_json=dep.derived_from, expires_at=expiry))
            claim = await self.ready_claim(claim)
            envelope = claim.envelope
            for admission_attempt in range(3):
                # Readiness precedes this <=1s native grant. After POST, only
                # existing authoritative unconsumed-PERMIT_EXPIRED recovery is
                # allowed; 503/timeout never enters the cold retry loop.
                permit = await self.checkpoint(claim, stage="generation", dependencies=dependencies, digest=digest)
                with self.sessions() as session:
                    job = RagChatJobRepository(session).fenced(b, claim.fence)
                    generation_deadline = millis(min(job.deadline_at, job.lease_expires_at, job.expires_at))
                request = InferenceRequest(contract="assistant-v2", request_id=stable_id("inference", b.job_id, claim.fence, admission_attempt),
                    manifest=manifest, dependency_hash=digest, permit=permit, prompt=prompt, prompt_digest=sha256(prompt.encode()),
                    deadline_ms=min(envelope.deadline_ms, generation_deadline))
                validate_inference_bytes(canonical_json(request.model_dump(mode="json")))
                try:
                    result = await self._bounded_call(claim, self.gateway.generate, request)
                    break
                except ContractRefusal as error:
                    if error.code != ErrorCode.PERMIT_EXPIRED:
                        raise
                    # A fresh native gate is safe only with authoritative proof
                    # that the old operation never started. Requesting it also
                    # cancels the old checkpoint under the same job lock.
                    with self.sessions() as session:
                        job = RagChatJobRepository(session).fenced(b, claim.fence)
                        old = session.get(Permit, (b.site, permit.permit_id))
                        if old is None or old.consumed_at is not None or job.generation_started_at is not None:
                            raise ContractRefusal(ErrorCode.PERMIT_USED) from error
            else:
                raise ContractRefusal(ErrorCode.PERMIT_EXPIRED)
            self._require_consumed(permit, claim)
            if result.manifest != manifest:
                raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
            with self.sessions.begin() as session:
                persist_result(session, claim, result)
            return True
        except (Exception, asyncio.CancelledError) as error:  # noqa: BLE001 -- quarantine ambiguous provider/driver failures
            # Record only closed refusal codes; never repr(error), prompts or
            # provider/SQL errors (which may include sensitive request values).
            with self.sessions.begin() as session:
                job = bound_job(session, b)
                if job.lease_fence == claim.fence and job.state not in {"delivered", "generated", "cancelled"}:
                    job.state = "uncertain" if job.generation_started_at else "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
                    job.failure_kind = error.code.value if isinstance(error, ContractRefusal) else ErrorCode.UNAVAILABLE.value
                self.permits.void_terminal(session, job)
            if isinstance(error, asyncio.CancelledError):
                raise
            return True
