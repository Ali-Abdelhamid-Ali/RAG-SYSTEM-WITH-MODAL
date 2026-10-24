"""AES-GCM result sealing and durable, receipt-driven result retention."""
from __future__ import annotations

import base64
import os
import re
from datetime import timedelta

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from contracts.assistant_v2.models import EncryptedResult, ErrorCode
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, dependency_hash, result_aad, sha256, validate_result_digests
from scr.DB.crud.jobs import RagChatJobRepository, at, binding_fields, bound_job, db_now, millis, stream_record
from scr.DB.models.assistant_v2 import Dependency, Permit, Result
from scr.shared.assistant_v2 import stable_id


def grounded_payload(manifest, answer, evidence):
    """Seal citations from the frozen prompt subset, never from model source IDs.

    All text/rerank dependencies remain in the manifest for authorization. Only
    this separately recorded, digest-bound prompt subset can become a citation.
    Missing metadata is ambiguous and refuses sealing without another inference.
    """
    ids = evidence.get('source_ids') if isinstance(evidence, dict) else None
    authorized = {d.dependency_id for d in manifest.dependencies if d.kind in {'chunk', 'neighbor'} and d.resource is not None}
    if (not isinstance(ids, list) or not ids or any(not isinstance(key, str) for key in ids)
            or len(ids) != len(set(ids)) or not set(ids).issubset(authorized)
            or evidence.get('prompt_digest') != manifest.assembled_prompt_digest):
        raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
    labels = {f'S{rank}': key for rank, key in enumerate(ids, 1)}
    # Delimiters prevent S1 matching S10 and plain source text matching a label.
    markers = {next(group for group in match.groups() if group) for match in re.finditer(
        r'\[(S[1-9][0-9]*)\]|\((S[1-9][0-9]*)\)|(?<!\w)(S[1-9][0-9]*)\s*:|«(S[1-9][0-9]*)»', answer)}
    asserted = markers.intersection(labels)
    citations = [{'label': label, 'dependency_id': key,
                  'attribution': 'model-asserted' if asserted else 'evidence-derived'}
                 for label, key in labels.items() if not asserted or label in asserted]
    return b'assistant-answer-v1\n' + canonical_json({'answer': answer, 'citations': citations, 'evidence': ids})


class SqlResultSealer:
    """Per-site key capability and authoritative dependency expiry.

    key_lookup(site) returns (key_id, 32-byte key); file/secret loading belongs
    to the deployment composition, with no default key or logging of material.
    """
    def __init__(self, session_factory, key_lookup):
        self.sessions = session_factory
        self.key_lookup = key_lookup

    def seal(self, *, result_id, manifest, plaintext, now_ms, provenance=None):  # noqa: ARG002 -- protocol clock is never authoritative
        if not isinstance(plaintext, bytes) or not plaintext or len(plaintext) > 65_535:
            raise ContractRefusal(ErrorCode.SIZE_LIMIT)
        with self.sessions.begin() as session:
            job = bound_job(session, manifest.binding)
            now = db_now(session)
            digest = dependency_hash(manifest)
            deps = session.scalars(select(Dependency).where(Dependency.site == manifest.binding.site,
                Dependency.job_id == manifest.binding.job_id, Dependency.source_revision == manifest.binding.source_revision,
                Dependency.dependency_hash == digest)).all()
            if len(deps) != len(manifest.dependencies) or job.state != "generating" or job.rag_library_selection_digest != digest or job.rag_library_selection_json != canonical_json(manifest.model_dump(mode="json")).decode():
                raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
            expiry = min([job.expires_at, now + timedelta(days=30), *(d.expires_at for d in deps)])
            if expiry <= now:
                raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
            if manifest.answer_mode == 'grounded':
                plaintext = grounded_payload(manifest, plaintext.decode('utf-8'), (job.ack_json or {}).get('prompt_evidence'))
            key_id, key = self.key_lookup(manifest.binding.site)
            if not isinstance(key, bytes) or len(key) != 32:
                raise ContractRefusal(ErrorCode.UNAVAILABLE)
            # The outbox unique(site,key_id,nonce) is the durable uniqueness
            # reservation. Nothing leaves this service before outbox commit.
            nonce = os.urandom(12)
            fields = dict(contract="assistant-v2", result_id=result_id, event_id=stable_id("result-event", result_id),
                          binding=manifest.binding, manifest=manifest, provenance=provenance, dependency_hash=digest, key_id=key_id,
                          nonce_b64=base64.b64encode(nonce).decode(), created_at_ms=millis(now), expires_at_ms=millis(expiry),
                          ciphertext_b64="AAAA", ciphertext_digest="0" * 64, aad_digest="0" * 64)
            provisional = EncryptedResult(**fields)
            aad = result_aad(provisional)
            ciphertext = AESGCM(key).encrypt(nonce, plaintext, aad)
            fields.update(ciphertext_b64=base64.b64encode(ciphertext).decode(), ciphertext_digest=sha256(ciphertext), aad_digest=sha256(aad))
            return EncryptedResult(**fields)


def result_wire(row, binding):
    manifest = dict(row.manifest_json)
    provenance = manifest.pop("_generation_provenance", None)
    return EncryptedResult(provenance=provenance, contract="assistant-v2", result_id=row.result_id, event_id=row.event_id, binding=binding,
                           manifest=manifest, dependency_hash=row.dependency_hash, algorithm=row.algorithm,
                           key_id=row.key_id, nonce_b64=base64.b64encode(row.nonce).decode(),
                           ciphertext_b64=base64.b64encode(row.ciphertext).decode(), ciphertext_digest=row.ciphertext_digest,
                           aad_digest=row.aad_digest, created_at_ms=millis(row.created_at), expires_at_ms=millis(row.expires_at))


def persist_result(session, claim, result):
    validate_result_digests(result)
    b = claim.envelope.binding
    job = RagChatJobRepository(session).fenced(b, claim.fence)
    now = db_now(session)
    if result.binding != b or result.dependency_hash != job.rag_library_selection_digest or result.created_at_ms > millis(now) or result.expires_at_ms <= millis(now):
        raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
    used = session.scalar(select(Permit).where(Permit.site == b.site, Permit.job_id == b.job_id,
        Permit.job_fence == claim.fence, Permit.stage == "generation", Permit.dependency_hash == result.dependency_hash,
        Permit.consumed_at.is_not(None)))
    deps = session.scalars(select(Dependency).where(Dependency.site == b.site, Dependency.job_id == b.job_id,
        Dependency.source_revision == b.source_revision, Dependency.dependency_hash == result.dependency_hash)).all()
    if (used is None or (result.provenance is not None and result.provenance.permit_id != used.permit_id)
            or len(deps) != len(result.manifest.dependencies) or at(result.expires_at_ms) > min([job.expires_at, *(d.expires_at for d in deps)])):
        raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
    existing = session.scalar(select(Result).where(Result.site == b.site, Result.job_id == b.job_id).with_for_update())
    if existing is not None:
        if result_wire(existing, b) != result:
            raise ContractRefusal(ErrorCode.IDEMPOTENCY_CONFLICT)
        return
    stream = stream_record(session, b.site, b.owner_pseudonym, b.channel_id)
    stream.stream_sequence += 1
    session.add(Result(**binding_fields(b), result_id=result.result_id, event_id=result.event_id,
                       manifest_json={**result.manifest.model_dump(mode="json"),
                           **({"_generation_provenance": result.provenance.model_dump(mode="json")} if result.provenance else {})},
                       dependency_hash=result.dependency_hash,
                       algorithm=result.algorithm, key_id=result.key_id, nonce=base64.b64decode(result.nonce_b64),
                       ciphertext=base64.b64decode(result.ciphertext_b64), ciphertext_digest=result.ciphertext_digest,
                       aad_digest=result.aad_digest, state="pending", stream_sequence=stream.stream_sequence,
                       created_at=at(result.created_at_ms), expires_at=at(result.expires_at_ms), next_attempt_at=now))
    job.state = "generated"


def receive_receipt(session, receipt):
    b = receipt.binding
    job = bound_job(session, b)
    now = db_now(session)
    row = session.scalar(select(Result).where(Result.site == b.site, Result.result_id == receipt.result_id).with_for_update())
    if row is None or (row.job_id, row.source_revision, row.owner_pseudonym, row.channel_id, row.dependency_hash, row.event_id) != (
        b.job_id, b.source_revision, b.owner_pseudonym, b.channel_id, receipt.dependency_hash, receipt.event_id
    ):
        raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
    digest = sha256(canonical_json(receipt.model_dump(mode="json")))
    if row.receipt_digest is not None:
        if row.receipt_digest != digest:
            raise ContractRefusal(ErrorCode.IDEMPOTENCY_CONFLICT)
        return
    if row.state != "pending" or row.expires_at <= now or receipt.committed_at_ms < millis(row.created_at) or receipt.committed_at_ms > millis(now):
        raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
    row.state = "receipted" if receipt.outcome == "stored" else "refused"
    row.receipt_event_id, row.vault_id, row.card_id = receipt.event_id, receipt.vault_id, receipt.card_id
    row.receipt_digest = digest
    row.receipted_at = now
    job.state = "delivered" if receipt.outcome == "stored" else "failed"
    job.completed_at = now
    job.envelope_json = None
    job.question = None
