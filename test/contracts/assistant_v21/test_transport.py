from __future__ import annotations

import base64
import hashlib
from copy import deepcopy

import pytest
from pydantic import ValidationError

from contracts.assistant_v21 import models as m
from contracts.assistant_v21 import rules as r
from .fixtures import D, E, F, NOW, U, V, W, binding, bundle, limits, manifest, owner, private, session, staging_receipt


def intent():
    return {**F, "domain": "private.upload", "owner": owner(), "session": session(), "upload_id": U,
            "resource_id": V, "resource_version": 1, "authority_id": "synthetic-upload", "media_type": "application/pdf",
            "expected_sha256": hashlib.sha256(b"synthetic").hexdigest(), "expected_bytes": 9, "max_parts": 1,
            "part_bytes": 1_048_576, "issued_at_ms": NOW, "expires_at_ms": NOW + 10_000,
            "original_authority": "own-rag-encrypted-original"}


def part():
    return {**F, "domain": "private.file-part", "upload_id": U, "resource_id": V, "resource_version": 1,
            "authority_id": "synthetic-upload", "part_index": 0, "part_count": 1, "offset": 0,
            "byte_length": 9, "part_sha256": hashlib.sha256(b"synthetic").hexdigest(),
            "data_b64": base64.b64encode(b"synthetic").decode()}


def test_private_transport_exact_bytes_hash_and_intent_binding():
    upload = m.PrivateUploadIntent.model_validate(intent())
    assert r.validate_file_part(m.PrivateFilePart.model_validate(part()), upload) == b"synthetic"
    for field, value in (("resource_id", W), ("resource_version", 2), ("part_sha256", D), ("authority_id", "foreign")):
        with pytest.raises(r.Refusal):
            r.validate_file_part(m.PrivateFilePart.model_validate(part() | {field: value}), upload)
    for field, value in (("offset", 1), ("part_index", 1), ("part_count", 2)):
        with pytest.raises(ValidationError):
            m.PrivateFilePart.model_validate(part() | {field: value})


def test_literal_bool_int_never_alias():
    from .fixtures import conversation, deployment
    for model, value, field, wrong in ((m.Conversation, conversation(), "is_ai_thread", 0),
                                       (m.ModelDeployment, deployment(), "min_containers", False)):
        with pytest.raises(ValidationError):
            model.model_validate(value | {field: wrong})


def full_manifest():
    value = manifest()
    value["assembled_prompt_digest"] = hashlib.sha256(b"synthetic prompt").hexdigest()
    return m.PromptManifest.model_validate(value)


def payload_digest(prompt):
    staged = m.InferenceRequest.model_validate({**F, "domain": "inference.staged", "certificates": bundle(),
        "manifest": prompt, "dependency_hash": r.wire_digest(prompt), "permit": None,
        "prompt": "synthetic prompt", "images": [], "deadline_ms": NOW + 1000})
    return r.staged_payload_digest(staged)


def permit(prompt, stage="generation"):
    return m.StagePermit.model_validate({**F, "payload_digest": payload_digest(prompt), "domain": "stage.permit", "permit_id": "synthetic-permit",
        "checkpoint_id": "synthetic-checkpoint", "binding": binding(), "current_session": session(), "stage": stage,
        "compute_mode": "allocate" if stage == "compute-start" else "not-compute",
        "dependency_hash": r.wire_digest(prompt), "deployment_manifest_digest": r.wire_digest(prompt.deployments),
        "required_roles": ["text-generation"], "issued_at_ms": NOW - 1, "start_before_ms": NOW + 999,
        "consumer": "gateway", "single_use": True})


def test_compute_start_carries_no_plaintext_and_generation_uses_new_permit():
    prompt = full_manifest()
    value = {**F, "payload_digest": payload_digest(prompt), "staging_receipt": staging_receipt(payload_digest(prompt)), "domain": "compute.start", "binding": binding(), "dependency_hash": r.wire_digest(prompt),
             "deployments": prompt.deployments.model_dump(), "permit": permit(prompt, "compute-start").model_dump(),
             "deadline_ms": NOW + 1000}
    request = m.ComputeStartRequest.model_validate(value)
    r.validate_compute_start(request, manifest=prompt, now_ms=NOW, current_epoch=1, family_revoked=False, used=False)
    for field in ("prompt", "images", "question", "history"):
        with pytest.raises(ValidationError):
            m.ComputeStartRequest.model_validate(value | {field: "forbidden"})
    inference = {**F, "certificates": bundle(), "domain": "inference.full", "manifest": prompt.model_dump(), "dependency_hash": r.wire_digest(prompt),
                 "permit": permit(prompt).model_dump(), "prompt": "synthetic prompt", "images": [], "deadline_ms": NOW + 1000}
    r.validate_inference(m.InferenceRequest.model_validate(inference), now_ms=NOW, current_epoch=1, family_revoked=False, used=False)
    with pytest.raises(ValidationError):
        m.InferenceRequest.model_validate(inference | {"permit": permit(prompt, "compute-start").model_dump()})
    with pytest.raises(r.Refusal, match="prompt-digest"):
        r.validate_inference(m.InferenceRequest.model_validate(inference | {"prompt": "changed"}), now_ms=NOW,
                             current_epoch=1, family_revoked=False, used=False)


def encrypted_result():
    prompt = full_manifest()
    value = {**F, "artifact_kind": "answer", "domain": "result.encrypted", "result_id": "synthetic-result", "result_version": 1,
             "binding": binding(), "manifest": prompt.model_dump(), "dependency_hash": r.wire_digest(prompt),
             "algorithm": "AES-256-GCM", "key_id": "synthetic-key-id", "nonce_b64": "AAAAAAAAAAAAAAAA",
             "ciphertext_b64": base64.b64encode(b"synthetic-ciphertext-with-tag").decode(),
             "ciphertext_digest": hashlib.sha256(b"synthetic-ciphertext-with-tag").hexdigest(),
             "aad_digest": D, "created_at_ms": NOW, "expires_at_ms": NOW + 1000}
    value["aad_digest"] = hashlib.sha256(r.result_aad(m.EncryptedResult.model_validate(value))).hexdigest()
    return value


def test_ciphertext_binding_and_aad_are_immutable_not_new_login_epoch():
    value = encrypted_result()
    result = m.EncryptedResult.model_validate(value)
    r.validate_encrypted_result(result)
    for field, changed in (("result_id", "foreign-result"), ("ciphertext_digest", E), ("aad_digest", E), ("result_version", 2)):
        with pytest.raises(r.Refusal):
            r.validate_encrypted_result(m.EncryptedResult.model_validate(value | {field: changed}))
    answer = {**F, "domain": "answer.payload", "binding": binding(), "result_id": result.result_id, "result_version": 1,
              "dependency_hash": result.dependency_hash, "answer": "synthetic answer", "citations": [],
              "answer_sha256": hashlib.sha256(b"synthetic answer").hexdigest()}
    r.validate_answer_payload(m.AnswerPayload.model_validate(answer), result)
    with pytest.raises(r.Refusal):
        r.validate_answer_payload(m.AnswerPayload.model_validate(answer | {"result_id": "foreign-result"}), result)


def test_storage_receipt_is_not_ready_and_no_optional_native_original_copy():
    upload = m.PrivateUploadIntent.model_validate(intent())
    value = {**F, "domain": "private.storage-receipt", "owner": owner(), "upload_id": U, "resource_id": V,
             "resource_version": 1, "storage_receipt_id": "synthetic-storage", "original_sha256": upload.expected_sha256,
             "byte_length": 9, "page_count": 1, "media_type": "application/pdf", "encrypted_at_rest": True,
             "file_validation": "server-verified-pdf", "ready_for_reuse": False}
    r.validate_storage_receipt(m.PrivateStorageReceipt.model_validate(value), upload)
    with pytest.raises(ValidationError):
        m.PrivateStorageReceipt.model_validate(value | {"ready_for_reuse": True})
    with pytest.raises(r.Refusal):
        r.validate_storage_receipt(m.PrivateStorageReceipt.model_validate(value | {"original_sha256": E}), upload)


def capability():
    return {**F, "domain": "capabilities.advertise", "bridge_release": D, "consumer_release": E,
            "contract_set_digest": D, "deployment_manifest_digest": E, "limits_digest": r.digest(limits()),
            "required_features": "browser-private-images-history-memory-citations-feedback-tracing-personal-thread",
            "sdk_version": "0.2.1", "negotiation": "exact-full-r1-or-deny", "issued_at_ms": NOW - 1,
            "expires_at_ms": NOW + 299_999}


def test_capabilities_exact_and_expired_or_mixed_profiles_denied():
    claim = m.Capabilities.model_validate(capability())
    kwargs = dict(expected_contract_digest=D, expected_deployment_digest=E, expected_limits_digest=r.digest(limits()), now_ms=NOW)
    r.negotiate_full(claim, claim, **kwargs)
    with pytest.raises(r.Refusal):
        r.negotiate_full(claim, m.Capabilities.model_validate(capability() | {"consumer_release": D}), **kwargs)
    with pytest.raises(r.Refusal):
        r.negotiate_full(claim, claim, **(kwargs | {"now_ms": NOW + 300_000}))


def test_source_revocation_and_logout_are_distinct_contracts():
    revoke = {**F, "domain": "session.revoke", "owner": owner(), "session_epoch": 1, "family_id": V,
              "revocation_id": "synthetic-revoke", "revoked_at_ms": NOW, "reason": "logout", "preserve_durable_data": True}
    m.SessionRevoke.model_validate(revoke)
    with pytest.raises(ValidationError):
        m.SessionRevoke.model_validate(revoke | {"preserve_durable_data": False})
    source = {**F, "domain": "source.revoke", "binding": binding(), "revocation_id": "synthetic-source-revoke",
              "source_revision": 1, "selection_version": 1, "forget_revision": 2,
              "effective_at_ms": NOW, "invalidation": "source-and-descendants"}
    m.SourceRevocation.model_validate(source)
    with pytest.raises(ValidationError):
        m.SourceRevocation.model_validate(source | {"source_revision": 0})
