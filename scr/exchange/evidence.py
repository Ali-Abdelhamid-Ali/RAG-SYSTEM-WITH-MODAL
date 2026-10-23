"""Read-only projections of authority records; no native calls or content reads.

Results use the existing manifest JSON storage frame: the reserved
_generation_provenance member is removed before validating PromptManifest.
It is part of EncryptedResult AAD, not part of the generation permit hash.
"""
from __future__ import annotations

import os
import re

from sqlalchemy import select
from sqlalchemy.orm import load_only

from contracts.assistant_v2.models import GROUNDED_TEMPLATE_DIGEST, Binding, ErrorCode, PromptDependency, PromptManifest
from contracts.assistant_v2.rules import ContractRefusal, idempotency_key, validate_result_digests
from scr.DB.clock import db_now
from scr.DB.crud.jobs import millis
from scr.DB.models.assistant_v2 import Checkpoint, Permit, Result
from scr.DB.models.rag_chat_job import RagChatJob
from scr.exchange.collector_store import CollectorStore
from scr.exchange.results import result_wire
from scr.shared.assistant_v2 import stable_id


def stamp(value):
    return millis(value) if value is not None else None


def capabilities():
    commit = os.environ.get('ASSISTANT_RELEASE_COMMIT', '')
    collectors = CollectorStore.configured()
    hooks = ['chain', 'negative', 'general', 'library']
    if collectors is not None and collectors.release_commit == commit:
        hooks.extend(h for h in collectors.hooks if h not in hooks)
    return {'schema': 'acceptance-v2-evidence', 'schema_version': 2, 'content_free': True,
            'release_commit': commit if re.fullmatch('[0-9a-f]{40}', commit) else None,
            'hooks': hooks,
            'delete_completion': ({'revision': 'delete-completion-v1', 'route': '/v2/acceptance/native_delete',
                'intent_route': '/v2/acceptance/cleanup_intent', 'selectors': ['run_id', 'doctype', 'name'],
                'resources': ['File', 'LMS Enrollment'], 'signed': True} if 'delete' in hooks and 'purge' in hooks else None),
            'operator_required': [h for h in ('index', 'purge', 'revocation_barrier', 'failure', 'modal_execution', 'hygiene', 'status', 'lifecycle', 'error_log') if h not in hooks]}


class EvidenceReader:
    def __init__(self, sessions):
        self.sessions = sessions

    def job(self, principal, *, job_id=None, source_id=None, source_revision=None):
        with self.sessions() as session:
            conditions = [RagChatJob.record_kind == 'job', RagChatJob.v2_site == principal.site,
                RagChatJob.v2_owner == principal.owner_user_id, RagChatJob.v2_channel == principal.channel_id]
            if job_id is not None:
                conditions.append(RagChatJob.wire_job_id == job_id)
            else:
                conditions.extend([RagChatJob.question_message_id == source_id, RagChatJob.source_revision == source_revision])
            metadata_columns = ('record_kind', 'v2_site', 'v2_owner', 'v2_channel', 'wire_job_id', 'question_message_id',
                'source_revision', 'expires_at', 'rag_library_selection_json', 'state', 'failure_kind', 'accepted_at',
                'generation_started_at', 'completed_at', 'updated_at', 'question_digest', 'lease_fence', 'ack_json')
            rows = session.scalars(select(RagChatJob).options(load_only(*(getattr(RagChatJob, key) for key in metadata_columns)))
                .where(*conditions).limit(2)).all()
            if len(rows) != 1 or rows[0].expires_at <= db_now(session):
                raise ContractRefusal(ErrorCode.NOT_AUTHORIZED)
            job = rows[0]
            binding = Binding(site=job.v2_site, owner_pseudonym=job.v2_owner, channel_id=job.v2_channel,
                source_id=job.question_message_id, source_revision=job.source_revision, job_id=job.wire_job_id)
            b = binding.model_dump(mode='json')
            event_key = idempotency_key(site=binding.site, purpose='jobs', event_type='submit',
                identity=binding.source_id, revision=binding.source_revision)
            event = session.scalar(select(RagChatJob.event_id).where(RagChatJob.record_kind == 'event',
                RagChatJob.v2_site == binding.site, RagChatJob.purpose == 'jobs', RagChatJob.idempotency_key == event_key))
            submissions = session.scalar(select(RagChatJob.attempts).where(RagChatJob.record_kind == 'event',
                RagChatJob.v2_site == binding.site, RagChatJob.purpose == 'jobs', RagChatJob.idempotency_key == event_key))
            checkpoints = session.scalars(select(Checkpoint).where(Checkpoint.site == binding.site,
                Checkpoint.job_id == binding.job_id).order_by(Checkpoint.created_at, Checkpoint.checkpoint_id).limit(101)).all()
            if len(checkpoints) > 100:
                raise ContractRefusal(ErrorCode.SIZE_LIMIT)
            points = []
            candidate_resources = None
            tuples = []
            for row in checkpoints:
                permit = session.scalar(select(Permit).where(Permit.site == binding.site, Permit.checkpoint_id == row.checkpoint_id))
                points.append({**b, 'checkpoint_id': row.checkpoint_id, 'stage': row.stage, 'state': row.state,
                    'dependency_hash': row.dependency_hash, 'policy_version': row.policy_version,
                    'created_at_ms': stamp(row.created_at), 'decided_at_ms': stamp(row.decided_at),
                    'refusal_code': row.refusal_code,
                    'decision': 'allow' if permit else 'deny' if row.state == 'denied' else row.state,
                    'permit_id': permit.permit_id if permit else None, 'consumer': permit.consumer if permit else None,
                    'issued_at_ms': stamp(permit.issued_at) if permit else None,
                    'start_before_ms': stamp(permit.start_before) if permit else None,
                    'consumed_at_ms': stamp(permit.consumed_at) if permit else None})
                if row.stage == 'scope' and permit and permit.consumed_at:
                    tuples = [dep.resource.model_dump(mode='json') for d in row.dependencies_json
                        if (dep := PromptDependency.model_validate(d)).resource is not None]
                if row.stage == 'text-rerank':
                    candidate_resources = [dep.resource.model_dump(mode='json') for d in row.dependencies_json
                        if (dep := PromptDependency.model_validate(d)).resource is not None]
            result_row = session.scalar(select(Result).where(Result.site == binding.site, Result.job_id == binding.job_id))
            manifest = PromptManifest.model_validate_json(job.rag_library_selection_json) if job.rag_library_selection_json else None
            # The shared keyring identity never authorizes another owner/channel;
            # the whole binding is checked above before result metadata is read.
            result, gateway = None, None
            if result_row and result_row.state != 'expired' and result_row.expires_at > db_now(session):
                wire = result_wire(result_row, binding)
                validate_result_digests(wire)
                provenance = wire.provenance
                result = {**b, 'result_id': wire.result_id, 'request_id': wire.result_id,
                    'dependency_hash': wire.dependency_hash, 'manifest_digest': wire.dependency_hash,
                    'ciphertext_digest': wire.ciphertext_digest, 'aad_digest': wire.aad_digest,
                    'created_at_ms': wire.created_at_ms, 'expires_at_ms': wire.expires_at_ms,
                    'model_id': wire.manifest.pins.model_id, 'model_digest': wire.manifest.pins.model_digest,
                    'deployment': deployment_evidence(wire.manifest),
                    # Digest validation is not decryption/MAC verification.
                    'digests_verified': True, 'seal_verified': False, 'provenance_in_aad': provenance is not None,
                    'permit_id': provenance.permit_id if provenance else None,
                    'execution_id': provenance.execution_id if provenance else None}
                result.update(answer_mode=wire.manifest.answer_mode, no_evidence_reason=wire.manifest.no_evidence_reason,
                    decision_policy_version=wire.manifest.decision_policy_version,
                    citations=[] if wire.manifest.answer_mode == 'general' else None)
                if provenance:
                    gateway = {**b, **provenance.model_dump(mode='json'), 'request_id': wire.result_id,
                        'http_request_id': provenance.gateway_request_id, 'dependency_hash': wire.dependency_hash,
                        'manifest_digest': wire.dependency_hash, 'processor': 'university-modal', 'fallback_used': False,
                        'deployment': deployment_evidence(wire.manifest)}
            terminal = job.state in {'failed', 'expired', 'cancelled', 'uncertain', 'delivered'}
            dependencies = [{'chunk_id': dep.dependency_id, 'digest': dep.digest, 'version': dep.version,
                'resource': dep.resource.model_dump(mode='json')} for dep in manifest.dependencies if dep.resource] if manifest else []
            observed = job.ack_json or {}
            return {'schema': 'acceptance-v2-evidence', 'schema_version': 2, 'content_free': True, 'binding': b, 'source_id': binding.source_id,
                'manifest': manifest.model_dump(mode='json') if manifest else None,
                'state': job.state, 'failure_code': job.failure_kind,
                'transitions': {'accepted_at_ms': stamp(job.accepted_at), 'generation_started_at_ms': stamp(job.generation_started_at),
                    'completed_at_ms': stamp(job.completed_at), 'updated_at_ms': stamp(job.updated_at)},
                'control': {**b, 'event_id': event, 'payload_digest': job.question_digest,
                    'submissions_observed': submissions,
                    'attempt_id': stable_id('attempt', binding.job_id, job.lease_fence) if job.lease_fence else None,
                    'attempt_fence': job.lease_fence},
                'checkpoints': points, 'retrieval': {**b, 'tuple_filter': tuples, 'dependencies': dependencies,
                    'manifest_sha256': observed.get('retrieval_manifest_sha256'),
                    **{k: observed.get(k) for k in ('text_reads', 'rerank_requests', 'search_completed', 'catalog_complete', 'course_authorized')}},
                'gateway': gateway, 'result': result,
                'receipt': {'receipt_id': result_row.receipt_event_id, 'vault_id': result_row.vault_id, 'card_id': result_row.card_id,
                    'receipted_at_ms': stamp(result_row.receipted_at)} if result_row else None,
                'negative': {**b, 'binding': b, 'terminal': terminal, 'outcome': 'refused' if job.state in {'failed', 'cancelled', 'expired'} else job.state,
                    'general_fallback_requests': observed.get('general_fallback_requests'),
                    'retrieved_resources': candidate_resources if tuples else [],
                    'cited_resources': [] if terminal and result is None else None,
                    'fallback_used': False},
                'revocation_barrier': {'supported': False, 'held_before_view': False}}


def deployment_evidence(manifest):
    deployment, pins = manifest.deployment.model_dump(mode='json'), manifest.pins.model_dump(mode='json')
    deployment.update({key: getattr(manifest.deployment, key) for key in (
        'cold_start_policy', 'cold_start_approval_version')})
    return {'app_name': deployment['app_id'], 'workspace': deployment['workspace_id'],
        'content_manifest_sha256': pins['model_digest'], 'tokenizer_sha256': pins['tokenizer_digest'],
        **{key: deployment[key] for key in ('deployment_id', 'compute_region', 'routing_region', 'gpu',
            'approval_version', 'cold_start_policy', 'cold_start_approval_version',
            'min_containers', 'max_containers', 'buffer_containers', 'target_concurrency', 'max_concurrency')},
        **{key: pins[key] for key in ('model_id', 'image_digest', 'policy_version', 'policy_digest')},
        # Server deployment pins describe the grounded base template; the
        # question-only general template is pinned separately in the manifest.
        'template_digest': GROUNDED_TEMPLATE_DIGEST if manifest.answer_mode == 'general' else pins['template_digest']}
