"""Full-r1 pure comparisons. None issue authority, mutate state or consume grants.

Callers must perform comparisons and replay/session/permit transitions in their
own durable transaction. A passing model or rule is NEVER an LMS authorization.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

from contracts.assistant_v21.models import (
    CONTROL_BYTES, INFERENCE_BYTES, PART_BODY_BYTES, MAX_TOTAL_IMAGE_BYTES, MAX_PROMPT_BYTES,
    PrivateIngestRequest, PrivateIngestPermit, PrivateIngestDecision, AcademicCleanupReceipt, AcademicIndexReadyReceipt,
    AcademicTombstone, PrivateResource,
    StagingLease, InferenceTransportPart, StagingReceipt, InferenceCommit, GatewayPrincipal, StagingAbort, StagingCleanupReceipt,
    ReadyAllocationProof, CpuRestageRequest, ReadinessRebindRequest, ReadinessRebindReceipt,
    AncestorNode, AncestryProof, history_reference, derivation_ancestry_digest,
    AcademicPartReceipt, NativeImagePartReceipt, AcademicCheckpointRequest, AcademicCheckpointDecision, AcademicServicePermit, AcademicCatalog,
    AcademicResource, resource_key, SDKPrincipal, CheckpointRequest, CheckpointDecision, DerivationReceipt, HistoryCertificate,
    BrowserRefreshRequest, BrowserTokenReceipt, PrivateOwnershipAck, PrivateReuseAuthority,
    NativeJobEnvelope, NativeImagePart, AcademicFilePart, TraceRetraction, TraceRetractionReceipt,
    ComputeReceipt, Limits, payload_binding,
 AnswerPayload, ComputeStartRequest, FileReadAuthority, InferenceRequest, PrivateFilePart, Binding, BrowserAuthAuthority, BrowserAuthExchange, BrowserJobSubmit,
    Capabilities, EncryptedResult, FullControl, FullResponse, NativeTurnAuthority,
    Owner, PrivateReady, PrivateStorageReceipt, PrivateUploadIntent, PromptManifest,
    SessionAuthority, StagePermit, ViewAuthority,
)


class Refusal(ValueError):
    """Safe fixed codes only; never include rejected input or validation details."""


def deny(code: str) -> None:
    raise Refusal(code)


def canonical_json(value: Any) -> bytes:
    def check(item: Any, depth: int = 0) -> None:
        if depth > 64:
            deny("json-depth")
        if isinstance(item, dict):
            if any(type(key) is not str for key in item):
                deny("json-key")
            for child in item.values():
                check(child, depth + 1)
        elif isinstance(item, list):
            for child in item:
                check(child, depth + 1)
        elif item is not None and type(item) not in {str, bool, int}:
            deny("json-type")
    check(value)
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (UnicodeEncodeError, ValueError, RecursionError):
        deny("json-shape")


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def wire_digest(model: Any) -> str:
    return digest(model.model_dump(mode="json"))


def parse_json(body: bytes, *, maximum_bytes: int = CONTROL_BYTES) -> Any:
    if type(body) is not bytes or len(body) > maximum_bytes:
        deny("size-limit")
    def pairs(items: list[tuple[str, Any]]) -> dict:
        result = {}
        for key, value in items:
            if key in result:
                deny("duplicate-key")
            result[key] = value
        return result
    def reject(_value: str) -> None:
        deny("json-number")
    try:
        result = json.loads(body.decode("utf-8"), object_pairs_hook=pairs, parse_float=reject, parse_constant=reject)
        canonical_json(result)
        return result
    except Refusal:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        deny("invalid-json")


def event_key(payload: Any) -> str:
    return digest(["assistant-v2.1", "full-r1", payload.domain, payload.model_dump(mode="json")])


def parse_control(body: bytes) -> FullControl:
    request = FullControl.model_validate(parse_json(body))
    if request.purpose == "native-feedback" and len(body) > 98_304:
        deny("sdk-feedback-http-cap")
    for event in request.events:
        if not hmac.compare_digest(event.idempotency_key, event_key(event.payload)):
            deny("event-digest")
    return request


def validate_control_principal(request: FullControl, *, principal: SDKPrincipal,
                               registered_owner: Owner | None, bootstrap_registration_permitted: bool = False,
                               expected_direction: str = "native-to-rag", now_ms: int | None = None,
                               negotiated_contract_set_digest: str | None = None,
                               expected_contract_set_digest: str | None = None) -> None:
    """SDKPrincipal is built ONLY from successfully verified SDK routing claims.

    Registered Owner is resolved server-side, never copied from request.owner.
    First native bootstrap may register a mapping under a scoped native signer;
    browser input and other operations cannot create that mapping implicitly.
    """
    if expected_direction not in {"native-to-rag", "rag-to-native"} or request.direction != expected_direction:
        deny("event-direction")
    claimed_owner = request.owner.owner_pseudonym if request.owner is not None else None
    if (request.site, request.purpose, claimed_owner, request.channel_id) != (
        principal.site, principal.purpose, principal.owner_pseudonym, principal.channel_id
    ):
        deny("principal-mismatch")
    if request.purpose == "library-admin":
        if any(isinstance(event.payload, (AcademicCheckpointRequest, AcademicCheckpointDecision)) for event in request.events):
            require_academic_extension(negotiated_contract_set_digest=negotiated_contract_set_digest,
                                       expected_contract_set_digest=expected_contract_set_digest)
        if registered_owner is not None:
            deny("principal-mismatch")
        return
    if registered_owner is not None:
        if registered_owner != request.owner:
            deny("owner-mapping-mismatch")
        return
    if not bootstrap_registration_permitted or request.direction != "native-to-rag" or not request.events or any(
        event.payload.domain != "browser.bootstrap" for event in request.events
    ):
        deny("owner-mapping-missing")
    if type(now_ms) is not int:
        deny("clock-shape")
    for event in request.events:
        authority = event.payload
        require_time(now_ms=now_ms, issued_at_ms=authority.issued_at_ms, expires_at_ms=authority.expires_at_ms, maximum_age_ms=60_000)
    # Native signed bootstrap is the authority for first mapping; persist exact mapping
    # using uniqueness + compare-on-conflict. Permission to register is adapter policy.


def validate_response(response: FullResponse, request: FullControl, request_body: bytes) -> None:
    if (response.site, response.purpose, response.poll_nonce, response.request_digest, response.owner, response.channel_id) != (
        request.site, request.purpose, request.poll_nonce, hashlib.sha256(request_body).hexdigest(), request.owner, request.channel_id
    ):
        deny("response-mismatch")
    for event in response.events:
        if event.idempotency_key != event_key(event.payload):
            deny("event-digest")
    expected = {(event.event_id, event.idempotency_key) for event in request.events}
    actual = {(ack.event_id, ack.idempotency_key) for ack in response.acks}
    if actual != expected or len(response.acks) != len(expected):
        deny("ack-mismatch")


def require_session(session: SessionAuthority, *, now_ms: int, owner: Owner, current_epoch: int, family_revoked: bool) -> None:
    if type(now_ms) is not int or type(current_epoch) is not int:
        deny("clock-shape")
    if session.owner != owner or session.session_epoch != current_epoch or family_revoked:
        deny("session-revoked")
    if not session.issued_at_ms <= now_ms < session.expires_at_ms:
        deny("session-expired")


def require_time(*, now_ms: int, issued_at_ms: int, expires_at_ms: int, maximum_age_ms: int) -> None:
    if any(type(value) is not int for value in (now_ms, issued_at_ms, expires_at_ms, maximum_age_ms)):
        deny("clock-shape")
    if not issued_at_ms <= now_ms < expires_at_ms or now_ms - issued_at_ms > maximum_age_ms:
        deny("authority-expired")


def validate_job_submit(submit: BrowserJobSubmit, turn: NativeTurnAuthority, *, session: SessionAuthority,
                        now_ms: int, current_epoch: int, family_revoked: bool, authority_used: bool) -> None:
    binding = turn.binding
    require_session(session, now_ms=now_ms, owner=binding.conversation.owner, current_epoch=current_epoch, family_revoked=family_revoked)
    if session != turn.session:
        deny("session-mismatch")
    expected = (turn.authority_id, binding.job_id, binding.conversation.conversation_id, binding.source_id,
                binding.source_revision, binding.selection_id, binding.selection_version)
    actual = (submit.authority_id, submit.job_id, submit.conversation_id, submit.source_id,
              submit.source_revision, submit.selection_id, submit.selection_version)
    if actual != expected or binding.native_turn_authority_id != turn.authority_id:
        deny("turn-mismatch")
    require_time(now_ms=now_ms, issued_at_ms=turn.issued_at_ms, expires_at_ms=turn.expires_at_ms, maximum_age_ms=30_000)
    if now_ms - turn.selection.native_acl_checked_at_ms not in range(0, 30_001):
        deny("scope-stale")
    if authority_used:
        deny("authority-used")
    # Native source/eligibility still needs a fresh checkpoint before each business start/read.


def validate_start(permit: StagePermit, manifest: PromptManifest, *, stage: str, consumer: str,
                   now_ms: int, current_epoch: int, family_revoked: bool, used: bool, expected_payload_digest: str | None = None, expected_compute_mode: str = "not-compute") -> None:
    require_session(permit.current_session, now_ms=now_ms, owner=manifest.binding.conversation.owner,
                    current_epoch=current_epoch, family_revoked=family_revoked)
    if (permit.binding, permit.stage, permit.consumer, permit.dependency_hash, permit.deployment_manifest_digest) != (
        manifest.binding, stage, consumer, wire_digest(manifest), wire_digest(manifest.deployments)
    ):
        deny("permit-binding")
    require_time(now_ms=now_ms, issued_at_ms=permit.issued_at_ms, expires_at_ms=permit.start_before_ms, maximum_age_ms=1000)
    if stage in {"compute-start", "generation"} and permit.required_roles != manifest.required_roles:
        deny("permit-roles")
    if permit.compute_mode != expected_compute_mode:
        deny("compute-mode-mismatch")
    if permit.payload_digest != expected_payload_digest:
        deny("permit-payload-binding")
    if stage in {"inference-stage", "compute-start", "generation"} and expected_payload_digest is None:
        deny("permit-payload-binding")
    if used:
        deny("permit-used")


def validate_historical_view(authority: ViewAuthority, *, binding: Binding, result_id: str, result_version: int,
                             dependency_hash: str, now_ms: int, current_epoch: int, family_revoked: bool) -> None:
    require_session(authority.current_session, now_ms=now_ms, owner=binding.conversation.owner,
                    current_epoch=current_epoch, family_revoked=family_revoked)
    if (authority.original_binding, authority.original_job_binding_digest, authority.result_id,
        authority.result_version, authority.dependency_hash) != (
        binding, wire_digest(binding), result_id, result_version, dependency_hash
    ):
        deny("view-binding")
    require_time(now_ms=now_ms, issued_at_ms=authority.issued_at_ms, expires_at_ms=authority.expires_at_ms, maximum_age_ms=1000)
    # Old submission epoch stays immutable; caller checks fresh native source closure.


def validate_browser_exchange(authority: BrowserAuthAuthority, exchange: BrowserAuthExchange, *, now_ms: int,
                              owner: Owner, current_epoch: int, transaction_id: str, cookie_transaction_verified: bool,
                              state_digest: str, nonce_digest: str, code_used: bool) -> None:
    """Comparison only. SQL claim/code burn MUST persist even if PKCE later fails.

    Correct transaction cookie + state proof is required before the claim. No
    token minting, refresh rotation or replay availability is implemented here.
    """
    if not cookie_transaction_verified or exchange.transaction_id != transaction_id or authority.transaction_id != transaction_id:
        deny("transaction-mismatch")
    if authority.owner != owner or authority.session_epoch != current_epoch:
        deny("session-revoked")
    if (authority.state_digest, authority.nonce_digest) != (state_digest, nonce_digest):
        deny("transaction-mismatch")
    if hashlib.sha256(exchange.state.encode("ascii")).hexdigest() != state_digest:
        deny("state-mismatch")
    require_time(now_ms=now_ms, issued_at_ms=authority.issued_at_ms, expires_at_ms=authority.expires_at_ms, maximum_age_ms=60_000)
    if code_used:
        deny("code-used")
    if not hmac.compare_digest(hashlib.sha256(exchange.code.encode("ascii")).hexdigest(), authority.code_digest):
        deny("code-mismatch")
    expected = base64.urlsafe_b64encode(hashlib.sha256(exchange.verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    if not hmac.compare_digest(expected, authority.pkce_challenge):
        deny("pkce-mismatch")


def private_fingerprint(ready: PrivateReady) -> str:
    resource = ready.resource
    return digest(["assistant-v2.1", "full-r1", "private-artifact", resource.site, resource.owner_pseudonym,
                   resource.ownership_version, resource.original_sha256, ready.parser_digest, ready.chunker_digest,
                   ready.embedding_digest, ready.tokenizer_digest, ready.schema_version])


def validate_private_fingerprint(ready: PrivateReady) -> None:
    if ready.artifact_fingerprint != private_fingerprint(ready):
        deny("artifact-fingerprint")


def validate_private_ready(ready: PrivateReady, *, ack: PrivateOwnershipAck, storage_receipt: PrivateStorageReceipt) -> None:
    validate_private_fingerprint(ready)
    validate_ownership_ack(ack, storage_receipt)
    resource = ready.resource
    if (resource.site, resource.owner_pseudonym, resource.ownership_version, resource.resource_id, resource.resource_version,
        resource.storage_receipt_id, resource.native_ownership_ack_id, resource.original_sha256, resource.byte_length,
        resource.page_count) != (
        storage_receipt.owner.site, storage_receipt.owner.owner_pseudonym, storage_receipt.owner.ownership_version,
        storage_receipt.resource_id, storage_receipt.resource_version, storage_receipt.storage_receipt_id,
        ack.native_ownership_ack_id, storage_receipt.original_sha256, storage_receipt.byte_length, storage_receipt.page_count
    ):
        deny("private-ready-ack-binding")


def validate_storage_receipt(receipt: PrivateStorageReceipt, intent: PrivateUploadIntent) -> None:
    if (receipt.owner, receipt.upload_id, receipt.resource_id, receipt.resource_version,
        receipt.original_sha256, receipt.byte_length, receipt.media_type) != (
        intent.owner, intent.upload_id, intent.resource_id, intent.resource_version,
        intent.expected_sha256, intent.expected_bytes, intent.media_type
    ):
        deny("storage-receipt-mismatch")


def validate_image_bytes(resource: Any, data: bytes) -> None:
    if type(data) is not bytes or len(data) != resource.byte_length or hashlib.sha256(data).hexdigest() != resource.original_sha256:
        deny("image-bytes-mismatch")
    # Actual decoding/type/pixel verification belongs to the bounded image port, not this hash guard.


def negotiate_full(bridge: Capabilities, consumer: Capabilities, *, expected_contract_digest: str,
                   expected_deployment_digest: str, expected_limits_digest: str, now_ms: int) -> None:
    for claim in (bridge, consumer):
        require_time(now_ms=now_ms, issued_at_ms=claim.issued_at_ms, expires_at_ms=claim.expires_at_ms, maximum_age_ms=300_000)
        if (claim.contract_set_digest, claim.deployment_manifest_digest, claim.limits_digest) != (expected_contract_digest, expected_deployment_digest, expected_limits_digest):
            deny("capability-mismatch")
    immutable = {"issued_at_ms", "expires_at_ms"}
    if bridge.model_dump(exclude=immutable) != consumer.model_dump(exclude=immutable):
        deny("capability-mismatch")
    # Caller must have verified each advertised release against its own deployment, not just equality.


def result_aad(result: EncryptedResult) -> bytes:
    return canonical_json({"contract": result.contract, "profile": result.profile, "domain": result.domain,
        "result_id": result.result_id, "result_version": result.result_version,
        "binding": result.binding.model_dump(mode="json"), "dependency_hash": result.dependency_hash,
        "algorithm": result.algorithm, "key_id": result.key_id, "artifact_kind": result.artifact_kind, "created_at_ms": result.created_at_ms,
        "expires_at_ms": result.expires_at_ms})


def validate_encrypted_result(result: EncryptedResult) -> None:
    try:
        ciphertext = base64.b64decode(result.ciphertext_b64, validate=True)
    except (ValueError, base64.binascii.Error):
        deny("ciphertext-shape")
    if len(ciphertext) < 16 or result.ciphertext_digest != hashlib.sha256(ciphertext).hexdigest():
        deny("ciphertext-digest")
    if result.dependency_hash != wire_digest(result.manifest) or result.aad_digest != hashlib.sha256(result_aad(result)).hexdigest():
        deny("result-binding")


def replay_outcome(*, stored_digest: str | None, incoming_digest: str) -> str:
    if stored_digest is None:
        return "accepted"
    if not hmac.compare_digest(stored_digest, incoming_digest):
        deny("idempotency-conflict")
    return "duplicate"


def validate_file_part(part: PrivateFilePart, intent: PrivateUploadIntent) -> bytes:
    if (part.upload_id, part.resource_id, part.resource_version, part.authority_id, part.part_count) != (
        intent.upload_id, intent.resource_id, intent.resource_version, intent.authority_id, intent.max_parts
    ):
        deny("part-binding")
    expected_bytes = min(intent.part_bytes, intent.expected_bytes - part.offset)
    if part.byte_length != expected_bytes:
        deny("part-size")
    try:
        data = base64.b64decode(part.data_b64, validate=True)
    except (ValueError, base64.binascii.Error):
        deny("part-encoding")
    if len(data) != part.byte_length or hashlib.sha256(data).hexdigest() != part.part_sha256:
        deny("part-digest")
    # SQL ordinal/hash uniqueness, encryption, storage, original digest and final PDF validation are C4.
    return data


def validate_file_read(authority: FileReadAuthority, *, resource: Any, now_ms: int,
                       current_epoch: int, family_revoked: bool) -> None:
    require_session(authority.current_session, now_ms=now_ms, owner=authority.current_session.owner,
                    current_epoch=current_epoch, family_revoked=family_revoked)
    if authority.resource != resource:
        deny("file-read-binding")
    require_time(now_ms=now_ms, issued_at_ms=authority.issued_at_ms, expires_at_ms=authority.expires_at_ms, maximum_age_ms=1000)


def validate_compute_start(request: ComputeStartRequest, *, manifest: PromptManifest, now_ms: int,
                           current_epoch: int, family_revoked: bool, used: bool, expected_compute_mode: str = "allocate") -> None:
    if request.compute_mode != expected_compute_mode:
        deny("compute-mode-mismatch")
    if (request.binding, request.dependency_hash, request.deployments) != (manifest.binding, wire_digest(manifest), manifest.deployments):
        deny("compute-binding")
    if now_ms >= request.deadline_ms:
        deny("deadline-expired")
    require_time(now_ms=now_ms, issued_at_ms=request.staging_receipt.validated_at_ms, expires_at_ms=request.staging_receipt.expires_at_ms, maximum_age_ms=300_000)
    validate_start(request.permit, manifest, stage="compute-start", consumer="gateway", now_ms=now_ms,
                   current_epoch=current_epoch, family_revoked=family_revoked, used=used, expected_payload_digest=request.payload_digest, expected_compute_mode=expected_compute_mode)


def validate_inference(request: InferenceRequest, *, now_ms: int, current_epoch: int, family_revoked: bool, used: bool, trusted_ancestry_nodes: dict[str, AncestorNode] | None = None) -> None:
    if request.domain != "inference.full" or request.permit is None:
        deny("generation-permit-required")
    if now_ms >= request.deadline_ms:
        deny("deadline-expired")
    if len(request.prompt.encode("utf-8")) > MAX_PROMPT_BYTES or len(canonical_json(request.manifest.model_dump(mode="json"))) > CONTROL_BYTES:
        deny("inference-component-size")
    if request.dependency_hash != wire_digest(request.manifest) or hashlib.sha256(request.prompt.encode("utf-8")).hexdigest() != request.manifest.assembled_prompt_digest:
        deny("prompt-digest")
    if sum(image.resource.byte_length for image in request.images) > MAX_TOTAL_IMAGE_BYTES:
        deny("image-total-limit")
    for image in request.images:
        try:
            data = base64.b64decode(image.data_b64, validate=True)
        except (ValueError, base64.binascii.Error):
            deny("image-encoding")
        validate_image_bytes(image.resource, data)
    validate_manifest_certificates(request.manifest, request.certificates, now_ms=now_ms, trusted_ancestry_nodes=trusted_ancestry_nodes)
    validate_start(request.permit, request.manifest, stage="generation", consumer="gateway", now_ms=now_ms,
                   current_epoch=current_epoch, family_revoked=family_revoked, used=used, expected_payload_digest=staged_payload_digest(request))


def parse_inference(body: bytes) -> InferenceRequest:
    return InferenceRequest.model_validate(parse_json(body, maximum_bytes=INFERENCE_BYTES))


def validate_answer_payload(payload: AnswerPayload, result: EncryptedResult) -> None:
    if (payload.binding, payload.result_id, payload.result_version, payload.dependency_hash) != (
        result.binding, result.result_id, result.result_version, result.dependency_hash
    ):
        deny("answer-binding")
    allowed = {citation.citation_id: citation for citation in result.manifest.citations}
    if any(allowed.get(citation.citation_id) != citation for citation in payload.citations):
        deny("answer-citation-mismatch")


def required_deployment_ids(manifest: PromptManifest) -> list[str]:
    roles = set(manifest.required_roles)
    return sorted({entry.deployment_id for entry in manifest.deployments.roles if entry.role in roles})


def validate_native_envelope(envelope: NativeJobEnvelope, submit: BrowserJobSubmit, *, session: SessionAuthority,
                             now_ms: int, current_epoch: int, family_revoked: bool, authority_used: bool) -> None:
    if now_ms >= envelope.deadline_ms:
        deny("deadline-expired")
    validate_job_submit(submit, envelope.authority, session=session, now_ms=now_ms, current_epoch=current_epoch,
                        family_revoked=family_revoked, authority_used=authority_used)


def validate_checkpoint_decision(decision: CheckpointDecision, request: CheckpointRequest, *, now_ms: int,
                                 current_epoch: int, family_revoked: bool, trusted_ancestry_nodes: dict[str, AncestorNode] | None = None) -> None:
    manifest = request.manifest
    validate_checkpoint_request(request, now_ms=now_ms, current_epoch=current_epoch, family_revoked=family_revoked, trusted_ancestry_nodes=trusted_ancestry_nodes)
    require_session(request.current_session, now_ms=now_ms, owner=manifest.binding.conversation.owner,
                    current_epoch=current_epoch, family_revoked=family_revoked)
    if not request.requested_at_ms <= decision.decided_at_ms <= now_ms < request.deadline_ms:
        deny("checkpoint-expired")
    if (decision.checkpoint_id, decision.binding, decision.stage, decision.dependency_hash, decision.deployment_manifest_digest, decision.payload_digest) != (
        request.checkpoint_id, manifest.binding, request.stage, wire_digest(manifest), wire_digest(manifest.deployments), request.payload_digest
    ):
        deny("checkpoint-binding")
    if decision.compute_mode != request.compute_mode:
        deny("compute-mode-mismatch")
    if decision.outcome == "allow":
        permit = decision.permit
        if permit.required_roles != request.required_roles or permit.consumer != request.consumer or permit.start_before_ms > request.deadline_ms:
            deny("checkpoint-permit-mismatch")
        if (permit.current_session.family_id, permit.current_session.session_epoch) != (
            request.current_session.family_id, request.current_session.session_epoch
        ):
            deny("session-mismatch")
        require_time(now_ms=now_ms, issued_at_ms=permit.issued_at_ms, expires_at_ms=permit.start_before_ms, maximum_age_ms=1000)


def validate_transport_retry(directive: Any, *, stored_request_digest: str, incoming_request_digest: str,
                             completed_attempts: int, now_ms: int, original_deadline_ms: int,
                             paid_started: bool, uncertain: bool, fresh_checkpoint: bool) -> None:
    if directive.mode in {"never", "dead-letter"} or paid_started or uncertain:
        deny("retry-forbidden")
    if type(completed_attempts) is not int or not 1 <= completed_attempts < 3 or completed_attempts + directive.remaining_attempts > 3:
        deny("retry-limit")
    if now_ms + directive.retry_after_ms >= original_deadline_ms:
        deny("deadline-expired")
    if directive.mode == "retry-identical-transport" and stored_request_digest != incoming_request_digest:
        deny("retry-body-changed")
    if directive.mode == "new-checkpoint" and not fresh_checkpoint:
        deny("fresh-checkpoint-required")
    # This never permits replaying an uncertain or already-started paid invocation.


def validate_history_certificate(certificate: HistoryCertificate, *, conversation: Any, now_ms: int,
                                 transcript_version: int, forget_revision: int) -> None:
    if certificate.conversation != conversation or certificate.transcript_version != transcript_version or certificate.forget_revision != forget_revision:
        deny("history-certificate-binding")
    require_time(now_ms=now_ms, issued_at_ms=certificate.issued_at_ms, expires_at_ms=certificate.expires_at_ms, maximum_age_ms=30_000)


def validate_derivation(receipt: DerivationReceipt, *, owner: Owner, forget_revision: int) -> None:
    if receipt.owner != owner or receipt.forget_revision != forget_revision:
        deny("derivation-revoked")
    if receipt.ancestry_digest != derivation_ancestry_digest(receipt.ancestors):
        deny("derivation-ancestry-digest")


def validate_manifest_certificates(manifest: PromptManifest, certificates: Any, *, now_ms: int, trusted_ancestry_nodes: dict[str, AncestorNode] | None = None) -> None:
    if certificates.binding != manifest.binding or wire_digest(certificates) != manifest.certificate_bundle_digest:
        deny("certificate-bundle-binding")
    owner = manifest.binding.conversation.owner
    history = {}
    for certificate in certificates.history:
        require_time(now_ms=now_ms, issued_at_ms=certificate.issued_at_ms, expires_at_ms=certificate.expires_at_ms, maximum_age_ms=30_000)
        if certificate.forget_revision != manifest.forget_revision:
            deny("history-revoked")
        for item in certificate.items:
            if item.item_id in history:
                deny("duplicate-history-item")
            history[item.item_id] = item
    derivations = {receipt.receipt_id: receipt for receipt in certificates.derivations}
    for receipt in derivations.values():
        validate_derivation(receipt, owner=owner, forget_revision=manifest.forget_revision)
    selected = {resource_key(resource): resource for resource in manifest.selection.resources}
    used_history, used_derivations = set(), set()
    for dep in manifest.dependencies:
        if dep.kind == "history":
            item = history.get(dep.provenance_ref)
            if item is None or (item.original_manifest.binding, wire_digest(item.original_manifest), item.content_sha256, item.native_revision) != (
                dep.origin_binding, dep.ancestor_manifest_digest, dep.digest, dep.version
            ):
                deny("history-dependency-certificate")
            used_history.add(dep.provenance_ref)
            ancestors = [item]
        elif dep.kind in {"summary", "memory"}:
            receipt = derivations.get(dep.provenance_ref)
            if receipt is None or receipt.domain != dep.kind + ".ready" or (receipt.ancestry_digest, receipt.content_sha256, receipt.generation) != (
                dep.ancestor_manifest_digest, dep.digest, dep.version
            ):
                deny("derivation-dependency-certificate")
            if dep.origin_binding not in [item.original_manifest.binding for item in receipt.ancestors]:
                deny("derivation-origin-binding")
            used_derivations.add(dep.provenance_ref)
            ancestors = receipt.ancestors
        else:
            continue
        for item in ancestors:
            validate_ancestry_item(item, current_binding=manifest.binding, trusted_nodes=trusted_ancestry_nodes)
            for resource in item.proof.resources():
                if selected.get(resource_key(resource)) != resource:
                    deny("ancestor-outside-selection")
    if used_history != set(history) or used_derivations != set(derivations):
        deny("unused-certificate")
    # All certified source bindings/resources still require fresh native closure at the checkpoint.


def validate_refresh(request: BrowserRefreshRequest, authority: BrowserAuthAuthority, *, session: SessionAuthority,
                     now_ms: int, original_family_expires_at_ms: int, stored_rotation: int,
                     current_epoch: int, family_revoked: bool, consumed: bool,
                     cookie_verified: bool, state_digest: str, nonce_digest: str) -> None:
    require_session(session, now_ms=now_ms, owner=authority.owner, current_epoch=current_epoch, family_revoked=family_revoked)
    if authority.domain != "browser.renew" or (request.family_id, request.rotation_revision) != (session.family_id, stored_rotation) or authority.family_id != session.family_id:
        deny("refresh-binding")
    if consumed:
        deny("refresh-reuse-revoke-family")
    if now_ms >= original_family_expires_at_ms:
        deny("family-expired")
    validate_browser_exchange(authority, request.exchange, now_ms=now_ms, owner=session.owner,
        current_epoch=current_epoch, transaction_id=request.exchange.transaction_id,
        cookie_transaction_verified=cookie_verified, state_digest=state_digest, nonce_digest=nonce_digest, code_used=False)
    # Rotation + code burn are SQL CAS; any reuse revokes whole family, never durable corpus/history.


def validate_refresh_receipt(receipt: BrowserTokenReceipt, *, family_id: str, previous_rotation: int,
                             original_family_expires_at_ms: int, now_ms: int) -> None:
    if (receipt.family_id, receipt.rotation_revision, receipt.family_expires_at_ms, receipt.issued_at_ms) != (
        family_id, previous_rotation + 1, original_family_expires_at_ms, now_ms
    ):
        deny("refresh-receipt-binding")


def validate_ownership_ack(ack: PrivateOwnershipAck, receipt: PrivateStorageReceipt) -> None:
    if (ack.owner, ack.upload_id, ack.resource_id, ack.resource_version, ack.storage_receipt_id, ack.storage_receipt_digest) != (
        receipt.owner, receipt.upload_id, receipt.resource_id, receipt.resource_version, receipt.storage_receipt_id, wire_digest(receipt)
    ):
        deny("ownership-ack-binding")
    if not ack.accepted or ack.code is not None:
        deny("ownership-not-accepted")


def validate_private_reuse(authority: PrivateReuseAuthority, ready: PrivateReady, *, now_ms: int,
                           current_epoch: int, family_revoked: bool, ack: PrivateOwnershipAck, storage_receipt: PrivateStorageReceipt) -> None:
    validate_private_ready(ready, ack=ack, storage_receipt=storage_receipt)
    require_session(authority.current_session, now_ms=now_ms, owner=authority.current_session.owner,
        current_epoch=current_epoch, family_revoked=family_revoked)
    if (authority.resource, authority.artifact_fingerprint, authority.derivative_generation) != (
        ready.resource, ready.artifact_fingerprint, ready.derivative_generation
    ):
        deny("private-reuse-binding")
    require_time(now_ms=now_ms, issued_at_ms=authority.issued_at_ms, expires_at_ms=authority.expires_at_ms, maximum_age_ms=1000)


def validate_native_file_part(part: NativeImagePart | AcademicFilePart | InferenceTransportPart) -> bytes:
    try:
        data = base64.b64decode(part.data_b64, validate=True)
    except (ValueError, base64.binascii.Error):
        deny("part-encoding")
    if len(data) != part.byte_length or hashlib.sha256(data).hexdigest() != part.part_sha256:
        deny("part-digest")
    return data


def parse_file_part(body: bytes, *, kind: str) -> Any:
    if kind in {"question-image", "academic"} and len(body) > CONTROL_BYTES:
        deny("native-file-http-cap")
    model = {"private": PrivateFilePart, "question-image": NativeImagePart, "academic": AcademicFilePart}.get(kind)
    if model is None:
        deny("file-port-kind")
    return model.model_validate(parse_json(body, maximum_bytes=PART_BODY_BYTES))


def validate_trace_retraction(receipt: TraceRetractionReceipt, request: TraceRetraction) -> None:
    if (receipt.binding, receipt.request_id, receipt.trace_ids, receipt.forget_revision) != (
        request.binding, request.request_id, request.trace_ids, request.forget_revision
    ):
        deny("retraction-binding")


def validate_compute_receipt(receipt: ComputeReceipt, request: ComputeStartRequest, manifest: PromptManifest) -> None:
    if (receipt.binding, receipt.compute_permit_id, receipt.dependency_hash, receipt.deployment_manifest_digest, receipt.payload_digest) != (
        request.binding, request.permit.permit_id, request.dependency_hash, wire_digest(request.deployments), request.payload_digest
    ):
        deny("compute-receipt-binding")
    if receipt.loaded_deployment_ids != required_deployment_ids(manifest):
        deny("compute-loaded-unrequested-deployment")
    if not request.permit.issued_at_ms <= receipt.ready_at_ms < request.deadline_ms:
        deny("compute-readiness-deadline")


def validate_manifest_turn(manifest: PromptManifest, envelope: NativeJobEnvelope) -> None:
    authority = envelope.authority
    if manifest.binding != authority.binding or manifest.selection != authority.selection:
        deny("manifest-turn-binding")
    question = next(dep for dep in manifest.dependencies if dep.kind == "question")
    if (question.digest, question.version) != (authority.question_sha256, authority.binding.source_revision):
        deny("manifest-question-digest")


def validate_history_read(request: Any, *, now_ms: int, current_epoch: int, family_revoked: bool) -> None:
    require_session(request.current_session, now_ms=now_ms, owner=request.conversation.owner,
                    current_epoch=current_epoch, family_revoked=family_revoked)
    # Current native transcript version + each source fence must still be checked before plaintext reads.


def validate_feedback_submit(submit: Any, feedback: Any, *, result: EncryptedResult, expected_answer_digest: str,
                             expected_trace_id: str | None, now_ms: int, current_epoch: int,
                             family_revoked: bool, authority_used: bool) -> None:
    if (submit.authority_id, submit.conversation_id, submit.job_id, submit.result_id, submit.result_version,
        submit.feedback_revision, submit.rating) != (
        feedback.authority_id, feedback.binding.conversation.conversation_id, feedback.binding.job_id,
        feedback.result_id, feedback.result_version, feedback.feedback_revision, feedback.rating
    ) or feedback.binding != result.binding or (feedback.result_id, feedback.result_version, feedback.answer_digest, feedback.trace_id) != (
        result.result_id, result.result_version, expected_answer_digest, expected_trace_id
    ):
        deny("feedback-binding")
    if feedback.current_session != feedback.gate.current_session:
        deny("session-mismatch")
    validate_start(feedback.gate, result.manifest, stage="feedback", consumer="bridge", now_ms=now_ms,
        current_epoch=current_epoch, family_revoked=family_revoked, used=authority_used)


def staged_payload_bytes(request: InferenceRequest) -> bytes:
    value = request.model_dump(mode="json")
    value.update(domain="inference.staged", permit=None)
    return canonical_json(value)


def staged_payload_digest(request: InferenceRequest) -> str:
    return hashlib.sha256(staged_payload_bytes(request)).hexdigest()


def require_staging_lease(lease: StagingLease, *, now_ms: int, current_epoch: int, family_revoked: bool,
                          current_fencing_token: int, tombstoned: bool, for_upload: bool = True) -> None:
    if type(current_epoch) is not int or current_epoch != lease.current_session.session_epoch or family_revoked:
        deny("session-revoked")
    if for_upload:
        require_session(lease.current_session, now_ms=now_ms, owner=lease.binding.conversation.owner, current_epoch=current_epoch, family_revoked=family_revoked)
        if now_ms >= lease.upload_before_ms:
            deny("staging-upload-expired")
    require_time(now_ms=now_ms, issued_at_ms=lease.issued_at_ms, expires_at_ms=lease.expires_at_ms, maximum_age_ms=300_000)
    if type(current_fencing_token) is not int or current_fencing_token != lease.fencing_token or tombstoned:
        deny("staging-fenced")


def validate_gateway_principal(principal: GatewayPrincipal, lease: StagingLease) -> None:
    owner = lease.binding.conversation.owner
    if (principal.site, principal.owner_pseudonym, principal.channel_id) != (owner.site, owner.owner_pseudonym, lease.binding.conversation.channel_id):
        deny("gateway-principal-binding")


def validate_staging_part(part: InferenceTransportPart, lease: StagingLease, *, now_ms: int, current_epoch: int,
                          family_revoked: bool, current_fencing_token: int, tombstoned: bool,
                          stored_part_digest: str | None) -> bytes:
    require_staging_lease(lease, now_ms=now_ms, current_epoch=current_epoch, family_revoked=family_revoked,
        current_fencing_token=current_fencing_token, tombstoned=tombstoned)
    if (part.lease_id, part.transfer_id, part.fencing_token, part.binding_digest, part.session_epoch, part.payload_digest,
        part.total_bytes, part.part_count) != (
        lease.lease_id, lease.transfer_id, lease.fencing_token, wire_digest(lease.binding), lease.current_session.session_epoch,
        lease.payload_digest, lease.total_bytes, lease.part_count
    ):
        deny("staging-part-binding")
    if len(canonical_json(part.model_dump(mode="json"))) > 98_304:
        deny("gateway-http-cap")
    data = validate_native_file_part(part)
    if stored_part_digest is not None and stored_part_digest != wire_digest(part):
        deny("staging-part-conflict-abort-required")
    # SQL uniqueness is (lease_id, fencing_token, part_index), plus exact wire digest on replay.
    return data


def assemble_staging(parts: list[InferenceTransportPart], lease: StagingLease, *, now_ms: int, current_epoch: int,
                     family_revoked: bool, current_fencing_token: int, tombstoned: bool, trusted_ancestry_nodes: dict[str, AncestorNode] | None = None) -> tuple[bytes, InferenceRequest]:
    if len(parts) != lease.part_count or [part.part_index for part in parts] != list(range(lease.part_count)):
        deny("staging-incomplete-or-order")
    chunks = [validate_staging_part(part, lease, now_ms=now_ms, current_epoch=current_epoch,
        family_revoked=family_revoked, current_fencing_token=current_fencing_token, tombstoned=tombstoned,
        stored_part_digest=None) for part in parts]
    raw = b"".join(chunks)
    if len(raw) != lease.total_bytes or hashlib.sha256(raw).hexdigest() != lease.payload_digest:
        deny("staging-complete-digest")
    request = parse_inference(raw)
    if request.domain != "inference.staged" or request.permit is not None or staged_payload_bytes(request) != raw:
        deny("staging-canonical-payload")
    if request.manifest.binding != lease.binding or request.dependency_hash != lease.dependency_hash or request.dependency_hash != wire_digest(request.manifest):
        deny("staging-content-binding")
    if lease.expires_at_ms > request.deadline_ms:
        deny("staging-deadline-binding")
    if now_ms >= request.deadline_ms or hashlib.sha256(request.prompt.encode("utf-8")).hexdigest() != request.manifest.assembled_prompt_digest:
        deny("staging-content-digest")
    if len(request.prompt.encode("utf-8")) > MAX_PROMPT_BYTES or len(canonical_json(request.manifest.model_dump(mode="json"))) > CONTROL_BYTES:
        deny("inference-component-size")
    validate_manifest_certificates(request.manifest, request.certificates, now_ms=now_ms, trusted_ancestry_nodes=trusted_ancestry_nodes)
    for image in request.images:
        try:
            decoded = base64.b64decode(image.data_b64, validate=True)
        except (ValueError, base64.binascii.Error):
            deny("image-encoding")
        validate_image_bytes(image.resource, decoded)
    # CPU decoder must verify signatures/mime/pixels/frames BEFORE issuing StagingReceipt.
    # No compute-start or GPU invocation is authorized by this function.
    return raw, request


def validate_staging_receipt(receipt: StagingReceipt, lease: StagingLease, request: InferenceRequest, *, now_ms: int,
                             current_epoch: int, family_revoked: bool, current_fencing_token: int, tombstoned: bool) -> None:
    require_staging_lease(lease, now_ms=now_ms, current_epoch=current_epoch, family_revoked=family_revoked,
        current_fencing_token=current_fencing_token, tombstoned=tombstoned, for_upload=False)
    if (receipt.lease_id, receipt.transfer_id, receipt.binding, receipt.session_epoch, receipt.fencing_token,
        receipt.payload_digest, receipt.total_bytes, receipt.part_count) != (
        lease.lease_id, lease.transfer_id, lease.binding, lease.current_session.session_epoch, lease.fencing_token,
        lease.payload_digest, lease.total_bytes, lease.part_count
    ) or receipt.expires_at_ms > lease.expires_at_ms or not lease.issued_at_ms <= receipt.validated_at_ms <= now_ms:
        deny("staging-receipt-binding")
    if staged_payload_digest(request) != lease.payload_digest:
        deny("staging-complete-digest")
    expected = {resource_key(image.resource): image.resource for image in request.images}
    actual = {resource_key(item.resource): item.resource for item in receipt.image_verifications}
    if expected != actual:
        deny("staging-decoder-certificate-set")
    require_time(now_ms=now_ms, issued_at_ms=receipt.validated_at_ms, expires_at_ms=receipt.expires_at_ms, maximum_age_ms=300_000)
    # Receipt origin must be the trusted CPU decoder port, not untrusted browser JSON.


def bind_inference_commit(commit: InferenceCommit, request: InferenceRequest, lease: StagingLease,
                          receipt: StagingReceipt, *, now_ms: int, current_epoch: int, family_revoked: bool,
                          current_fencing_token: int, tombstoned: bool, generation_permit_used: bool, trusted_ancestry_nodes: dict[str, AncestorNode] | None = None) -> InferenceRequest:
    validate_staging_receipt(receipt, lease, request, now_ms=now_ms, current_epoch=current_epoch,
        family_revoked=family_revoked, current_fencing_token=current_fencing_token, tombstoned=tombstoned)
    if (commit.permit.current_session.family_id, commit.permit.current_session.session_epoch) != (lease.current_session.family_id, lease.current_session.session_epoch):
        deny("commit-session-binding")
    if request.domain != "inference.staged" or request.permit is not None:
        deny("commit-payload-phase")
    if (commit.lease_id, commit.transfer_id, commit.fencing_token, commit.binding_digest, commit.payload_digest) != (
        lease.lease_id, lease.transfer_id, lease.fencing_token, wire_digest(lease.binding), lease.payload_digest
    ) or commit.permit.permit_id == lease.permit.permit_id:
        deny("commit-lease-binding")
    if commit.compute_receipt.loaded_deployment_ids != required_deployment_ids(request.manifest):
        deny("compute-loaded-unrequested-deployment")
    if not receipt.validated_at_ms <= commit.compute_receipt.ready_at_ms <= commit.permit.issued_at_ms <= now_ms:
        deny("commit-start-order")
    full = InferenceRequest.model_validate(request.model_dump() | {"domain": "inference.full", "permit": commit.permit})
    validate_inference(full, now_ms=now_ms, current_epoch=current_epoch, family_revoked=family_revoked, used=generation_permit_used, trusted_ancestry_nodes=trusted_ancestry_nodes)
    # Consumer MUST atomically CAS generation permit + fence immediately before actual model invoke.
    return full


def validate_staging_cleanup(receipt: StagingCleanupReceipt, abort: StagingAbort) -> None:
    if (receipt.lease_id, receipt.transfer_id, receipt.fencing_token, receipt.tombstone_generation) != (
        abort.lease_id, abort.transfer_id, abort.fencing_token, abort.tombstone_generation
    ):
        deny("staging-cleanup-binding")


def validate_checkpoint_request(request: CheckpointRequest, *, now_ms: int, current_epoch: int, family_revoked: bool, trusted_ancestry_nodes: dict[str, AncestorNode] | None = None) -> None:
    manifest = request.manifest
    require_session(request.current_session, now_ms=now_ms, owner=manifest.binding.conversation.owner,
        current_epoch=current_epoch, family_revoked=family_revoked)
    require_time(now_ms=now_ms, issued_at_ms=request.requested_at_ms, expires_at_ms=request.deadline_ms, maximum_age_ms=30_000)
    validate_manifest_certificates(manifest, request.certificates, now_ms=now_ms, trusted_ancestry_nodes=trusted_ancestry_nodes)
    if request.staging_receipt is not None:
        require_time(now_ms=now_ms, issued_at_ms=request.staging_receipt.validated_at_ms,
            expires_at_ms=request.staging_receipt.expires_at_ms, maximum_age_ms=300_000)
    if request.compute_receipt is not None:
        if request.compute_receipt.dependency_hash != wire_digest(manifest) or request.compute_receipt.deployment_manifest_digest != wire_digest(manifest.deployments):
            deny("checkpoint-compute-binding")
        if request.compute_receipt.loaded_deployment_ids != required_deployment_ids(manifest):
            deny("compute-loaded-unrequested-deployment")
    # Native producer STILL resolves every binding/source/resource against current native state.


def validate_ancestry_item(item: Any, *, current_binding: Binding, trusted_nodes: dict[str, AncestorNode] | None) -> None:
    current_owner = current_binding.conversation.owner
    for node in item.proof.nodes:
        binding = node.manifest.binding
        if binding.job_id == current_binding.job_id:
            deny("ancestry-current-job-cycle")
        if binding.conversation.owner != current_owner:
            deny("ancestor-cross-owner")
        key = wire_digest(node.manifest)
        if trusted_nodes is None or trusted_nodes.get(key) != node:
            deny("ancestry-prior-record-unverified")
    # Node records must come from authenticated prior certificates/receipts/native records.
    # Producer and consumer resolve independently; a body-declared dictionary is not a trust port.


def _restage_content(request: InferenceRequest) -> dict:
    """Remove freshness only, never ownership, ancestry, content or source closure."""
    raw = request.model_dump(mode="json")
    raw["manifest"].pop("certificate_bundle_digest")
    raw.pop("dependency_hash")
    for certificate in raw["certificates"]["history"]:
        for key in ("certificate_id", "issued_at_ms", "expires_at_ms"):
            certificate.pop(key)
    return raw


def validate_cpu_restage(restage: CpuRestageRequest, *, old_request: InferenceRequest,
                         new_request: InferenceRequest, old_lease: StagingLease, new_lease: StagingLease,
                         trusted_ready: ReadyAllocationProof | None, recorded_abort: StagingAbort | None,
                         completed_restage_count: int, generation_started: bool, source_revoked: bool,
                         now_ms: int, current_epoch: int, family_revoked: bool,
                         current_fencing_token: int, tombstoned: bool,
                         trusted_ancestry_nodes: dict[str, AncestorNode] | None = None) -> None:
    # All trusted_* / recorded_* / counters are port results, never request fields.
    if type(completed_restage_count) is not int or completed_restage_count != 0 or generation_started or source_revoked:
        deny("restage-unavailable")
    if trusted_ready is None or restage.ready_proof != trusted_ready or recorded_abort != restage.old_abort:
        deny("restage-origin-unverified")
    if (old_lease.restage_index, new_lease.restage_index, new_lease.predecessor_lease_id) != (0, 1, old_lease.lease_id):
        deny("restage-once-only")
    if (restage.binding, old_request.manifest.binding, new_request.manifest.binding, new_lease.binding) != (old_lease.binding,) * 4:
        deny("restage-binding")
    if (restage.old_lease_id, restage.new_lease_id, restage.old_payload_digest, restage.new_payload_digest) != (
        old_lease.lease_id, new_lease.lease_id, staged_payload_digest(old_request), staged_payload_digest(new_request)
    ) or old_lease.payload_digest != restage.old_payload_digest or new_lease.payload_digest != restage.new_payload_digest:
        deny("restage-payload-binding")
    if old_request.domain != "inference.staged" or new_request.domain != "inference.staged" or old_request.permit is not None or new_request.permit is not None:
        deny("restage-payload-phase")
    if _restage_content(old_request) != _restage_content(new_request):
        deny("restage-content-changed")
    if (restage.original_deadline_ms, new_request.deadline_ms) != (old_request.deadline_ms,) * 2 or now_ms >= old_request.deadline_ms or new_lease.expires_at_ms > old_request.deadline_ms:
        deny("restage-original-deadline")
    if (old_lease.current_session.family_id, old_lease.current_session.session_epoch) != (new_lease.current_session.family_id, new_lease.current_session.session_epoch):
        deny("restage-session-changed")
    proof = restage.ready_proof
    if (proof.family_id, proof.session_epoch, proof.deployment_manifest_digest, proof.physical_deployment_ids) != (
        new_lease.current_session.family_id, current_epoch, wire_digest(new_request.manifest.deployments), required_deployment_ids(new_request.manifest)
    ):
        deny("restage-allocation-binding")
    require_time(now_ms=now_ms, issued_at_ms=proof.issued_at_ms, expires_at_ms=proof.expires_at_ms, maximum_age_ms=1000)
    if (recorded_abort.transfer_id, recorded_abort.fencing_token) != (old_lease.transfer_id, old_lease.fencing_token) or not old_lease.issued_at_ms <= recorded_abort.effective_at_ms <= now_ms:
        deny("restage-abort-binding")
    require_staging_lease(new_lease, now_ms=now_ms, current_epoch=current_epoch, family_revoked=family_revoked,
        current_fencing_token=current_fencing_token, tombstoned=tombstoned, for_upload=True)
    validate_manifest_certificates(new_request.manifest, new_request.certificates, now_ms=now_ms,
        trusted_ancestry_nodes=trusted_ancestry_nodes)


def validate_readiness_rebind(request: ReadinessRebindRequest, *, old_request: InferenceRequest,
                             new_request: InferenceRequest, old_lease: StagingLease, new_lease: StagingLease,
                             trusted_ready: ReadyAllocationProof | None, recorded_abort: StagingAbort | None,
                             completed_restage_count: int, generation_started: bool, source_revoked: bool,
                             now_ms: int, current_epoch: int, family_revoked: bool,
                             current_fencing_token: int, tombstoned: bool, compute_permit_used: bool,
                             trusted_ancestry_nodes: dict[str, AncestorNode] | None = None) -> None:
    validate_cpu_restage(request.restage, old_request=old_request, new_request=new_request,
        old_lease=old_lease, new_lease=new_lease, trusted_ready=trusted_ready, recorded_abort=recorded_abort,
        completed_restage_count=completed_restage_count, generation_started=generation_started,
        source_revoked=source_revoked, now_ms=now_ms, current_epoch=current_epoch,
        family_revoked=family_revoked, current_fencing_token=current_fencing_token, tombstoned=tombstoned,
        trusted_ancestry_nodes=trusted_ancestry_nodes)
    compute = request.compute_request
    if compute.deadline_ms != request.restage.original_deadline_ms:
        deny("restage-original-deadline")
    validate_staging_receipt(compute.staging_receipt, new_lease, new_request, now_ms=now_ms,
        current_epoch=current_epoch, family_revoked=family_revoked,
        current_fencing_token=current_fencing_token, tombstoned=tombstoned)
    validate_compute_start(compute, manifest=new_request.manifest, now_ms=now_ms, current_epoch=current_epoch,
        family_revoked=family_revoked, used=compute_permit_used, expected_compute_mode="reuse-ready")
    # Consumer CAS once-only restage + fresh compute permit before CPU registry rebind.
    # This port MUST NOT call prepare, wake, allocate or invoke; no automatic paid fallback.


def validate_readiness_rebind_receipt(receipt: ReadinessRebindReceipt, request: ReadinessRebindRequest, *, now_ms: int) -> None:
    restage, compute = request.restage, request.compute_request
    if (receipt.restage_id, receipt.old_ready_proof_id, receipt.new_lease_id, receipt.allocation_handle_digest) != (
        restage.restage_id, restage.ready_proof.proof_id, restage.new_lease_id, restage.ready_proof.allocation_handle_digest
    ):
        deny("readiness-receipt-binding")
    ready = receipt.compute_receipt
    if (ready.binding, ready.payload_digest, ready.compute_permit_id, ready.dependency_hash, ready.deployment_manifest_digest,
        ready.loaded_deployment_ids) != (compute.binding, compute.payload_digest, compute.permit.permit_id,
        compute.dependency_hash, wire_digest(compute.deployments), restage.ready_proof.physical_deployment_ids):
        deny("readiness-receipt-allocation")
    if not compute.permit.issued_at_ms <= ready.ready_at_ms <= now_ms < compute.deadline_ms:
        deny("readiness-receipt-order")
    # C5 must prove trusted handle origin and actual billing; this rule proves wire consistency only.


def validate_academic_original(resource: AcademicResource, data: bytes) -> None:
    if type(data) is not bytes or len(data) != resource.byte_length or hashlib.sha256(data).hexdigest() != resource.original_sha256:
        deny("academic-original-digest")
    if resource.source_kind == "native-lesson-text":
        try:
            text = data.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            deny("academic-lesson-encoding")
        if len(text) != resource.text_codepoint_count or "\x00" in text or text.encode("utf-8") != data:
            deny("academic-lesson-canonical-bytes")
    # PDF structural/page validation is the trusted parser port, never a fabricated lesson PDF.
    # Native producer must select only the declared public field and pinned canonicalizer.


# Additive file receipts and academic service comparisons only. No I/O or authority issuance.
def require_academic_extension(*, negotiated_contract_set_digest: str | None,
                               expected_contract_set_digest: str | None) -> None:
    if (type(expected_contract_set_digest) is not str or re_digest(expected_contract_set_digest) is False
            or negotiated_contract_set_digest != expected_contract_set_digest):
        deny("academic-extension-not-negotiated")


def re_digest(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def validate_native_part_receipt(receipt: AcademicPartReceipt | NativeImagePartReceipt,
                                 part: AcademicFilePart | NativeImagePart, *, request_body: bytes,
                                 request_method: str, request_path: str, request_nonce: str,
                                 request_principal: SDKPrincipal, response_principal: SDKPrincipal,
                                 registered_binding: Binding | None,
                                 negotiated_contract_set_digest: str | None,
                                 expected_contract_set_digest: str | None) -> str:
    """Principals/nonce come from actual SDK verification, never response/body claims.

    accepted/duplicate proves only this durable part receipt, never assembled
    content, native ACK, index readiness, student access or GPU authorization.
    """
    require_academic_extension(negotiated_contract_set_digest=negotiated_contract_set_digest,
                               expected_contract_set_digest=expected_contract_set_digest)
    if type(part) is AcademicFilePart:
        if type(receipt) is not AcademicPartReceipt or registered_binding is not None:
            deny("native-part-kind")
        expected = (part.site, "library-admin", None, None)
        branch = "academic"
    elif type(part) is NativeImagePart:
        if type(receipt) is not NativeImagePartReceipt or registered_binding != part.binding:
            deny("native-part-binding")
        expected = (part.resource.site, "library", part.binding.conversation.owner.owner_pseudonym,
                    part.binding.conversation.channel_id)
        if receipt.binding_digest != wire_digest(part.binding):
            deny("native-part-binding")
        branch = "images"
    else:
        deny("native-part-kind")
    for principal in (request_principal, response_principal):
        if (principal.site, principal.purpose, principal.owner_pseudonym, principal.channel_id) != expected:
            deny("native-part-principal")
    if request_method != "PUT" or request_path != f"/v2/bridge/files/full-r1/{branch}/{part.transfer_id}/parts/{part.part_index}":
        deny("native-part-path")
    if type(request_nonce) is not str or not 1 <= len(request_nonce) <= 128 or not request_nonce.isascii() or any(
        character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.:-" for character in request_nonce
    ) or not request_nonce[0].isalnum():
        deny("native-part-nonce")
    if type(request_body) is not bytes or len(request_body) > CONTROL_BYTES or request_body != canonical_json(part.model_dump(mode="json")):
        deny("native-part-request-bytes")
    validate_native_file_part(part)
    if (receipt.site, receipt.transfer_id, receipt.part_index, receipt.part_count, receipt.resource_digest,
        receipt.part_sha256, receipt.byte_length, receipt.request_digest, receipt.request_nonce) != (
        expected[0], part.transfer_id, part.part_index, part.part_count, wire_digest(part.resource),
        part.part_sha256, part.byte_length, hashlib.sha256(request_body).hexdigest(), request_nonce
    ):
        deny("native-part-receipt-binding")
    return receipt.outcome


def validate_academic_checkpoint_request(request: AcademicCheckpointRequest, *, principal: SDKPrincipal,
        trusted_catalog: AcademicCatalog, trusted_deployments: Any, expected_ingest_id: str,
        original_deadline_ms: int, source_observation_digest: str, transfer_manifest_digest: str,
        now_ms: int, negotiated_contract_set_digest: str | None, expected_contract_set_digest: str | None,
        source_current: bool = False, service_registry_authorized: bool = False,
        c5_activation_authorized: bool = False, used_checkpoint: bool = False, paid_started: bool = False,
        trusted_ready: dict[str, Any] | None = None) -> None:
    """Caller supplies trusted catalog/source/assembly/registry, NEVER body-derived.

    C5 activation defaults closed. A source digest or this model is not proof of
    trusted readiness, actual native authority, a consumed CAS or paid execution.
    """
    require_academic_extension(negotiated_contract_set_digest=negotiated_contract_set_digest,
                               expected_contract_set_digest=expected_contract_set_digest)
    if source_current is not True or service_registry_authorized is not True or c5_activation_authorized is not True:
        deny("academic-service-closed")
    if used_checkpoint is not False or paid_started is not False:
        deny("academic-service-replay")
    if (principal.site, principal.purpose, principal.owner_pseudonym, principal.channel_id) != (
        trusted_catalog.site, "library-admin", None, None
    ):
        deny("academic-service-principal")
    if (request.site, request.resource, request.catalog_event_id, request.catalog_digest, request.deployments,
        request.ingest_id, request.original_deadline_ms, request.source_observation_digest, request.transfer_manifest_digest) != (
        trusted_catalog.site, trusted_catalog.resource, trusted_catalog.catalog_event_id, wire_digest(trusted_catalog),
        trusted_deployments, expected_ingest_id, original_deadline_ms, source_observation_digest, transfer_manifest_digest
    ):
        deny("academic-service-source-binding")
    require_time(now_ms=now_ms, issued_at_ms=request.requested_at_ms, expires_at_ms=request.deadline_ms,
                 maximum_age_ms=1000)
    if now_ms >= original_deadline_ms:
        deny("academic-service-deadline")
    if request.stage == "compute-start":
        if trusted_ready is not None:
            deny("academic-service-unexpected-readiness")
        return
    keys = {"site", "ingest_id", "resource_digest", "transfer_manifest_digest", "deployment_manifest_digest",
            "compute_permit_id", "allocation_handle_digest", "ready_receipt_digest", "issued_at_ms", "expires_at_ms",
            "origin", "state", "paid_invocation_started"}
    if type(trusted_ready) is not dict or set(trusted_ready) != keys:
        deny("academic-service-readiness-closed")
    if (trusted_ready["site"], trusted_ready["ingest_id"], trusted_ready["resource_digest"],
        trusted_ready["transfer_manifest_digest"], trusted_ready["deployment_manifest_digest"],
        trusted_ready["compute_permit_id"], trusted_ready["allocation_handle_digest"], trusted_ready["ready_receipt_digest"],
        trusted_ready["origin"], trusted_ready["state"], trusted_ready["paid_invocation_started"]) != (
        request.site, request.ingest_id, wire_digest(request.resource), request.transfer_manifest_digest,
        request.deployment_manifest_digest, request.compute_permit_id, request.allocation_handle_digest,
        request.ready_receipt_digest, "C5-trusted-owned-ready-registry", "ready-owned-before-embedding", False
    ) or type(trusted_ready["paid_invocation_started"]) is not bool:
        deny("academic-service-readiness-binding")
    if type(trusted_ready["issued_at_ms"]) is not int or type(trusted_ready["expires_at_ms"]) is not int:
        deny("academic-service-readiness-window")
    require_time(now_ms=now_ms, issued_at_ms=trusted_ready["issued_at_ms"],
                 expires_at_ms=trusted_ready["expires_at_ms"], maximum_age_ms=1000)
    if (not trusted_ready["issued_at_ms"] <= request.requested_at_ms or trusted_ready["expires_at_ms"] > original_deadline_ms
            or not 0 < trusted_ready["expires_at_ms"] - trusted_ready["issued_at_ms"] <= 1000):
        deny("academic-service-readiness-window")


def validate_academic_checkpoint_decision(decision: AcademicCheckpointDecision,
                                          request: AcademicCheckpointRequest, *, now_ms: int) -> None:
    """Transport comparison only; use validate_academic_service_start before action."""
    if (decision.site, decision.ingest_id, decision.checkpoint_id, decision.request_digest, decision.stage) != (
        request.site, request.ingest_id, request.checkpoint_id, wire_digest(request), request.stage
    ) or not request.requested_at_ms <= decision.decided_at_ms <= now_ms < request.deadline_ms:
        deny("academic-service-decision-binding")
    if decision.permit is None:
        return
    permit = decision.permit
    if (permit.resource, permit.catalog_digest, permit.source_observation_digest, permit.transfer_manifest_digest,
        permit.deployment_manifest_digest, permit.original_deadline_ms, permit.required_roles, permit.consumer,
        permit.readiness_origin, permit.ready_receipt_digest, permit.allocation_handle_digest, permit.compute_permit_id) != (
        request.resource, request.catalog_digest, request.source_observation_digest, request.transfer_manifest_digest,
        request.deployment_manifest_digest, request.original_deadline_ms, request.required_roles, request.consumer,
        request.readiness_origin, request.ready_receipt_digest, request.allocation_handle_digest, request.compute_permit_id
    ) or permit.start_before_ms > request.deadline_ms:
        deny("academic-service-permit-binding")
    require_time(now_ms=now_ms, issued_at_ms=permit.issued_at_ms, expires_at_ms=permit.start_before_ms, maximum_age_ms=1000)


def validate_academic_service_start(permit: AcademicServicePermit, request: AcademicCheckpointRequest, *,
        principal: SDKPrincipal, trusted_catalog: AcademicCatalog, trusted_deployments: Any, expected_ingest_id: str,
        original_deadline_ms: int, source_observation_digest: str, transfer_manifest_digest: str,
        now_ms: int, negotiated_contract_set_digest: str | None, expected_contract_set_digest: str | None,
        source_current: bool = False, service_registry_authorized: bool = False,
        c5_activation_authorized: bool = False, used_checkpoint: bool = False, paid_started: bool = False,
        trusted_ready: dict[str, Any] | None = None) -> None:
    """Pure pre-CAS comparison, NOT invoke/allocate/ready proof. Default is closed.

    Future C5 must consume (site,ingest,stage,permit/fence) once durably; changing
    transport_attempt/checkpoint IDs never authorizes a second paid invocation.
    """
    validate_academic_checkpoint_request(request, principal=principal, trusted_catalog=trusted_catalog,
        trusted_deployments=trusted_deployments, expected_ingest_id=expected_ingest_id,
        original_deadline_ms=original_deadline_ms, source_observation_digest=source_observation_digest,
        transfer_manifest_digest=transfer_manifest_digest, now_ms=now_ms,
        negotiated_contract_set_digest=negotiated_contract_set_digest, expected_contract_set_digest=expected_contract_set_digest,
        source_current=source_current, service_registry_authorized=service_registry_authorized,
        c5_activation_authorized=c5_activation_authorized, used_checkpoint=used_checkpoint,
        paid_started=paid_started, trusted_ready=trusted_ready)
    decision = AcademicCheckpointDecision(contract="assistant-v2.1", profile="full-r1",
        domain="academic.checkpoint-decision", site=permit.site, ingest_id=permit.ingest_id,
        checkpoint_id=permit.checkpoint_id, request_digest=permit.request_digest, stage=permit.stage,
        outcome="allow", permit=permit, code=None, retry={"mode":"never", "remaining_attempts":0,
            "retry_after_ms":0, "automatic_paid_dispatch":False}, decided_at_ms=permit.issued_at_ms)
    validate_academic_checkpoint_decision(decision, request, now_ms=now_ms)


# Opt-in resource lifecycle comparisons. Never a physical proof, CAS or GPU call.
def validate_resource_lifecycle_control(request: FullControl, *, principal: SDKPrincipal,
        registered_owner: Owner | None, expected_direction: str,
        negotiated_contract_set_digest: str | None, expected_contract_set_digest: str | None,
        producer_registry_authorized: bool = False) -> None:
    """New consumers MUST use this wrapper for the four additive domains.

    principal comes only from successful SDK verification of canonical HTTP bytes;
    producer_registry_authorized comes from the server key/producer registry, not
    service_identity/body claims. Old concrete validators remain unchanged.
    """
    extension = (PrivateIngestRequest, PrivateIngestDecision, AcademicCleanupReceipt, AcademicIndexReadyReceipt)
    if any(isinstance(event.payload, extension) for event in request.events):
        require_academic_extension(negotiated_contract_set_digest=negotiated_contract_set_digest,
                                   expected_contract_set_digest=expected_contract_set_digest)
    if any(isinstance(event.payload, (AcademicCleanupReceipt, AcademicIndexReadyReceipt)) for event in request.events):
        if producer_registry_authorized is not True:
            deny("lifecycle-producer-closed")
    for event in request.events:
        if event.idempotency_key != event_key(event.payload):
            deny("event-digest")
    validate_control_principal(request, principal=principal, registered_owner=registered_owner,
        expected_direction=expected_direction, negotiated_contract_set_digest=negotiated_contract_set_digest,
        expected_contract_set_digest=expected_contract_set_digest)


def validate_private_ingest_request(request: PrivateIngestRequest, *, principal: SDKPrincipal,
        registered_owner: Owner, current_session: SessionAuthority, registered_resource: PrivateResource,
        storage_receipt: PrivateStorageReceipt, ownership_ack: PrivateOwnershipAck,
        trusted_deployments: Any, extraction_manifest_digest: str, expected_upload_id: str,
        expected_ingest_id: str, original_deadline_ms: int, phase_started_ms: int, now_ms: int,
        current_epoch: int, family_revoked: bool,
        negotiated_contract_set_digest: str | None, expected_contract_set_digest: str | None,
        resource_current: bool = False, storage_registry_authorized: bool = False,
        c5_activation_authorized: bool = False, checkpoint_used: bool = True,
        paid_stage_started: bool = True, trusted_ready: dict[str, Any] | None = None) -> None:
    """Independent upload admission; no chat/job/Binding is manufactured.

    All registered_* / trusted_* values and booleans are server-side facts. C5
    consumes the ingest/stage/checkpoint once under a durable CAS before action.
    paid_stage_started refers to this stage, not a prior compute-start allocation.
    """
    require_academic_extension(negotiated_contract_set_digest=negotiated_contract_set_digest,
                               expected_contract_set_digest=expected_contract_set_digest)
    if resource_current is not True or storage_registry_authorized is not True or c5_activation_authorized is not True:
        deny("private-ingest-closed")
    if checkpoint_used is not False or paid_stage_started is not False:
        deny("private-ingest-replay")
    if type(phase_started_ms) is not int or not phase_started_ms <= now_ms < phase_started_ms + 1000:
        deny("private-ingest-phase-expired")
    require_session(current_session, now_ms=now_ms, owner=registered_owner,
                    current_epoch=current_epoch, family_revoked=family_revoked)
    if current_session.issued_at_ms < phase_started_ms:
        deny("private-ingest-session-not-fresh")
    if (principal.site, principal.purpose, principal.owner_pseudonym, principal.channel_id) != (
        registered_owner.site, "library", registered_owner.owner_pseudonym, registered_owner.parent_channel_id
    ):
        deny("private-ingest-principal")
    if (request.owner, request.family_id, request.session_epoch, request.resource, request.upload_id,
        request.ingest_id, request.original_deadline_ms, request.deployments, request.extraction_manifest_digest) != (
        registered_owner, current_session.family_id, current_session.session_epoch, registered_resource,
        expected_upload_id, expected_ingest_id, original_deadline_ms, trusted_deployments, extraction_manifest_digest
    ):
        deny("private-ingest-binding")
    validate_ownership_ack(ownership_ack, storage_receipt)
    if (storage_receipt.owner, storage_receipt.upload_id, storage_receipt.resource_id, storage_receipt.resource_version,
        storage_receipt.storage_receipt_id, storage_receipt.original_sha256, storage_receipt.byte_length,
        storage_receipt.page_count, ownership_ack.native_ownership_ack_id, request.storage_receipt_digest,
        request.ownership_ack_digest) != (
        registered_owner, request.upload_id, registered_resource.resource_id, registered_resource.resource_version,
        registered_resource.storage_receipt_id, registered_resource.original_sha256, registered_resource.byte_length,
        registered_resource.page_count, registered_resource.native_ownership_ack_id, wire_digest(storage_receipt), wire_digest(ownership_ack)
    ):
        deny("private-ingest-storage-binding")
    require_time(now_ms=now_ms, issued_at_ms=request.requested_at_ms,
                 expires_at_ms=min(request.deadline_ms, original_deadline_ms), maximum_age_ms=1000)
    if request.stage == "compute-start":
        if trusted_ready is not None:
            deny("private-ingest-unexpected-ready")
        return
    expected = {"origin": "C5-trusted-owned-ready-registry", "state": "ready-owned-before-embedding",
        "owner_digest": wire_digest(registered_owner), "family_id": current_session.family_id,
        "session_epoch": current_session.session_epoch, "upload_id": request.upload_id,
        "ingest_id": request.ingest_id, "resource_digest": wire_digest(request.resource),
        "storage_receipt_digest": request.storage_receipt_digest, "ownership_ack_digest": request.ownership_ack_digest,
        "extraction_manifest_digest": request.extraction_manifest_digest,
        "deployment_manifest_digest": request.deployment_manifest_digest, "compute_permit_id": request.compute_permit_id,
        "allocation_handle_digest": request.allocation_handle_digest, "ready_receipt_digest": request.ready_receipt_digest,
        "paid_stage_started": False}
    if type(trusted_ready) is not dict or set(trusted_ready) != set(expected) | {"issued_at_ms", "expires_at_ms"}:
        deny("private-ingest-ready-closed")
    if any(type(trusted_ready[key]) is not type(value) or trusted_ready[key] != value for key, value in expected.items()):
        deny("private-ingest-ready-binding")
    require_time(now_ms=now_ms, issued_at_ms=trusted_ready["issued_at_ms"],
                 expires_at_ms=trusted_ready["expires_at_ms"], maximum_age_ms=1000)
    if not 0 < trusted_ready["expires_at_ms"] - trusted_ready["issued_at_ms"] <= 1000 or trusted_ready["expires_at_ms"] > original_deadline_ms:
        deny("private-ingest-ready-window")


def validate_private_ingest_permit(permit: PrivateIngestPermit, request: PrivateIngestRequest, **context: Any) -> None:
    """Pure pre-consumption check; context is exactly the request rule's arguments.

    Native phase start is supplied from BEFORE the first native query/lock wait.
    Session refresh cannot restart that budget or extend the original ingest end.
    """
    validate_private_ingest_request(request, **context)
    if permit.current_session != context["current_session"]:
        deny("private-ingest-permit-session")
    fields = ("resource", "upload_id", "ingest_id", "checkpoint_id", "storage_receipt_digest",
        "ownership_ack_digest", "extraction_manifest_digest", "deployment_manifest_digest", "stage", "required_roles",
        "consumer", "original_deadline_ms", "activation", "readiness_origin", "ready_receipt_digest",
        "allocation_handle_digest", "compute_permit_id")
    if any(getattr(permit, field) != getattr(request, field) for field in fields) or permit.request_digest != wire_digest(request):
        deny("private-ingest-permit-binding")
    if not context["phase_started_ms"] <= permit.issued_at_ms <= context["now_ms"] or permit.start_before_ms > min(
        context["phase_started_ms"] + 1000, request.deadline_ms, request.original_deadline_ms
    ):
        deny("private-ingest-permit-phase")
    require_time(now_ms=context["now_ms"], issued_at_ms=permit.issued_at_ms,
                 expires_at_ms=permit.start_before_ms, maximum_age_ms=1000)


def validate_private_ingest_decision(decision: PrivateIngestDecision, request: PrivateIngestRequest, *, now_ms: int) -> None:
    """Correlation only. An allow is unusable without validate_private_ingest_permit.

    A deny never grants starts; transport retry directives never grant paid retry.
    """
    fields = ("owner", "family_id", "session_epoch", "resource", "ingest_id", "checkpoint_id", "stage")
    if any(getattr(decision, field) != getattr(request, field) for field in fields) or decision.request_digest != wire_digest(request):
        deny("private-ingest-decision-binding")
    if not request.requested_at_ms <= decision.decided_at_ms <= now_ms < request.deadline_ms:
        deny("private-ingest-decision-window")
    if decision.permit is not None:
        permit = decision.permit
        fields = ("resource", "upload_id", "ingest_id", "checkpoint_id", "storage_receipt_digest", "ownership_ack_digest",
            "extraction_manifest_digest", "deployment_manifest_digest", "stage", "required_roles", "consumer",
            "original_deadline_ms", "activation", "readiness_origin", "ready_receipt_digest", "allocation_handle_digest", "compute_permit_id")
        if any(getattr(permit, field) != getattr(request, field) for field in fields) or permit.start_before_ms > request.deadline_ms:
            deny("private-ingest-permit-binding")
        require_time(now_ms=now_ms, issued_at_ms=permit.issued_at_ms, expires_at_ms=permit.start_before_ms, maximum_age_ms=1000)


def _resource_lifecycle_receipt_guard(receipt: AcademicCleanupReceipt | AcademicIndexReadyReceipt, *,
        principal: SDKPrincipal, trusted_facts: dict[str, Any] | None, now_ms: int,
        negotiated_contract_set_digest: str | None, expected_contract_set_digest: str | None,
        source_current: bool, producer_registry_authorized: bool, c5_activation_authorized: bool,
        cas_authorized: bool, receipt_consumed: bool) -> None:
    """Facts MUST be read from the trusted C5 producer registry, never the payload.

    CAS/replay booleans represent trusted local Source/Event state. The caller
    still performs a durable compare-and-transition; this function mutates nothing.
    Duplicate accepted receipts return a prior result outside this transition.
    """
    require_academic_extension(negotiated_contract_set_digest=negotiated_contract_set_digest,
                               expected_contract_set_digest=expected_contract_set_digest)
    if any(value is not True for value in (source_current, producer_registry_authorized, c5_activation_authorized, cas_authorized)):
        deny("academic-lifecycle-closed")
    if receipt_consumed is not False:
        deny("academic-lifecycle-replay")
    if (principal.site, principal.purpose, principal.owner_pseudonym, principal.channel_id) != (receipt.site, "library-admin", None, None):
        deny("academic-lifecycle-principal")
    expected = {"origin": "C5-trusted-academic-lifecycle-registry", "receipt": receipt.model_dump(mode="json")}
    if type(trusted_facts) is not dict or set(trusted_facts) != set(expected) | {"checked_at_ms", "expires_at_ms"}:
        deny("academic-lifecycle-facts")
    # Reject bool/int equivalence and non-JSON records even in a trusted adapter.
    if canonical_json({key: trusted_facts[key] for key in expected}) != canonical_json(expected):
        deny("academic-lifecycle-facts")
    require_time(now_ms=now_ms, issued_at_ms=trusted_facts["checked_at_ms"],
                 expires_at_ms=trusted_facts["expires_at_ms"], maximum_age_ms=1000)
    if not receipt.observed_at_ms <= trusted_facts["checked_at_ms"] or not 0 < trusted_facts["expires_at_ms"] - trusted_facts["checked_at_ms"] <= 1000:
        deny("academic-lifecycle-observation-expired")


def validate_academic_cleanup_receipt(receipt: AcademicCleanupReceipt, *, principal: SDKPrincipal,
        trusted_tombstone: AcademicTombstone, expected_source_event_id: str,
        trusted_facts: dict[str, Any] | None, now_ms: int,
        negotiated_contract_set_digest: str | None, expected_contract_set_digest: str | None,
        source_current: bool = False, producer_registry_authorized: bool = False,
        c5_activation_authorized: bool = False, cas_authorized: bool = False, receipt_consumed: bool = True) -> None:
    """No ACK/signature/body alone authorizes C4a acknowledge_withdrawal/restage."""
    _resource_lifecycle_receipt_guard(receipt, principal=principal, trusted_facts=trusted_facts, now_ms=now_ms,
        negotiated_contract_set_digest=negotiated_contract_set_digest, expected_contract_set_digest=expected_contract_set_digest,
        source_current=source_current, producer_registry_authorized=producer_registry_authorized,
        c5_activation_authorized=c5_activation_authorized, cas_authorized=cas_authorized, receipt_consumed=receipt_consumed)
    if (receipt.site, receipt.resource, receipt.source_event_id, receipt.source_idempotency_key,
        receipt.operation_id, receipt.operation_fence, receipt.tombstone_digest) != (
        trusted_tombstone.site, trusted_tombstone.resource, expected_source_event_id, event_key(trusted_tombstone),
        trusted_tombstone.tombstone_id, trusted_tombstone.generation, wire_digest(trusted_tombstone)
    ):
        deny("academic-cleanup-binding")


def validate_academic_index_ready_receipt(receipt: AcademicIndexReadyReceipt, *, principal: SDKPrincipal,
        trusted_catalog: AcademicCatalog, expected_source_event_id: str, expected_ingest_id: str,
        transfer_manifest_digest: str, extraction_manifest_digest: str,
        trusted_facts: dict[str, Any] | None, now_ms: int,
        negotiated_contract_set_digest: str | None, expected_contract_set_digest: str | None,
        source_current: bool = False, producer_registry_authorized: bool = False,
        c5_activation_authorized: bool = False, cas_authorized: bool = False, receipt_consumed: bool = True) -> None:
    """Actual index facts, Source/Event CAS and post-HTTP source check are required."""
    _resource_lifecycle_receipt_guard(receipt, principal=principal, trusted_facts=trusted_facts, now_ms=now_ms,
        negotiated_contract_set_digest=negotiated_contract_set_digest, expected_contract_set_digest=expected_contract_set_digest,
        source_current=source_current, producer_registry_authorized=producer_registry_authorized,
        c5_activation_authorized=c5_activation_authorized, cas_authorized=cas_authorized, receipt_consumed=receipt_consumed)
    if (receipt.site, receipt.resource, receipt.source_event_id, receipt.source_idempotency_key, receipt.ingest_id,
        receipt.operation_id, receipt.operation_fence, receipt.catalog_digest, receipt.transfer_manifest_digest,
        receipt.extraction_manifest_digest) != (
        trusted_catalog.site, trusted_catalog.resource, expected_source_event_id, event_key(trusted_catalog), expected_ingest_id,
        trusted_catalog.catalog_event_id, trusted_catalog.resource.catalog_generation, wire_digest(trusted_catalog),
        transfer_manifest_digest, extraction_manifest_digest
    ):
        deny("academic-index-binding")
