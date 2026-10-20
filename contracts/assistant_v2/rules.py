"""Pure contract rules; these functions do not grant permissions or store state."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any
from urllib.parse import quote, urlsplit

from contracts.assistant_v2.models import (
    CONTROL_BYTES,
    INFERENCE_BYTES,
    Binding,
    ControlRequest,
    ControlResponse,
    EncryptedResult,
    ErrorCode,
    InferenceRequest,
    PromptManifest,
    StagePermit,
)

COVERED_COMPONENTS = (
    "@method", "@authority", "@target-uri", "content-digest", "x-raven-version",
    "x-raven-purpose", "x-raven-site", "x-chat-owner", "x-raven-channel",
)


class ContractRefusal(ValueError):
    def __init__(self, code: ErrorCode):
        self.code = code
        super().__init__(code.value)


def canonical_json(value: Any) -> bytes:
    """Restricted canonical JSON: sorted keys, UTF-8, no floats/NaN or duplicates.

    Applies to hashes, never to reserialization of an already signed HTTP body.
    Wire models contain only integers, strings, booleans, null, arrays and maps.
    """
    def check(item: Any) -> None:
        if isinstance(item, dict):
            if any(not isinstance(k, str) for k in item):
                raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
            for v in item.values():
                check(v)
        elif isinstance(item, list):
            for v in item:
                check(v)
        elif item is not None and not isinstance(item, (str, bool, int)):
            raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
    check(value)
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dependency_hash(manifest: PromptManifest) -> str:
    return sha256(canonical_json(manifest.model_dump(mode="json")))


def idempotency_key(*, site: str, purpose: str, event_type: str, identity: str, revision: int) -> str:
    return sha256(canonical_json(["assistant-v2", site, purpose, event_type, identity, revision]))


def replay_outcome(*, original_digest: str | None, incoming_digest: str) -> str:
    """Reference comparison only; WP3 must compare/insert under SQL uniqueness."""
    if original_digest is None:
        return "accepted"
    if not hmac.compare_digest(original_digest, incoming_digest):
        raise ContractRefusal(ErrorCode.IDEMPOTENCY_CONFLICT)
    return "duplicate"


def validate_start(permit: StagePermit, *, now_ms: int, binding: Binding, stage: str, digest: str, consumer: str, used: bool) -> None:
    """Reference rules; live implementations check + consume atomically in SQL."""
    if (permit.binding, permit.stage, permit.dependency_hash, permit.consumer) != (binding, stage, digest, consumer):
        raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
    if used:
        raise ContractRefusal(ErrorCode.PERMIT_USED)
    if now_ms < permit.issued_at_ms:
        raise ContractRefusal(ErrorCode.PERMIT_NOT_YET_VALID)
    if now_ms >= permit.start_before_ms:
        raise ContractRefusal(ErrorCode.PERMIT_EXPIRED)


def validate_control_bytes(body: bytes) -> ControlRequest:
    if len(body) > CONTROL_BYTES:
        raise ContractRefusal(ErrorCode.SIZE_LIMIT)
    return ControlRequest.model_validate(parse_json(body))


def validate_inference_bytes(body: bytes) -> InferenceRequest:
    if len(body) > INFERENCE_BYTES:
        raise ContractRefusal(ErrorCode.SIZE_LIMIT)
    request = InferenceRequest.model_validate(parse_json(body))
    if request.dependency_hash != dependency_hash(request.manifest) or request.prompt_digest != sha256(request.prompt.encode("utf-8")) or request.prompt_digest != request.manifest.assembled_prompt_digest:
        raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
    return request


def result_aad(result: EncryptedResult) -> bytes:
    aad = {
        "contract": result.contract, "result_id": result.result_id,
        "binding": result.binding.model_dump(mode="json"), "dependency_hash": result.dependency_hash,
        "algorithm": result.algorithm, "key_id": result.key_id,
        "created_at_ms": result.created_at_ms, "expires_at_ms": result.expires_at_ms,
    }
    if result.provenance is not None:
        aad["provenance"] = result.provenance.model_dump(mode="json")
    if result.manifest.decision_policy_version is not None:
        aad.update({key: getattr(result.manifest, key) for key in
                    ("answer_mode", "no_evidence_reason", "decision_policy_version", "course_id")})
    return canonical_json(aad)


def validate_result_digests(result: EncryptedResult) -> None:
    if (result.dependency_hash != dependency_hash(result.manifest) or
            result.aad_digest != sha256(result_aad(result)) or
            len(base64.b64decode(result.ciphertext_b64, validate=True)) < 16 or
            result.ciphertext_digest != sha256(base64.b64decode(result.ciphertext_b64, validate=True))):
        raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)


def routing_claim(value: str | None) -> str:
    if value is None:
        return ""
    if not value or len(value.encode("utf-8")) > 255 or any(ord(c) < 32 for c in value):
        raise ContractRefusal(ErrorCode.AUTH_INVALID)
    return quote(value, safe="-._~")


def canonical_hmac(*, method: str, authority: str, target_uri: str, body: bytes, purpose: str, site: str,
                   owner: str | None, channel: str | None, created: int, expires: int, nonce: str, key_id: str) -> str:
    """Exact base emitted by scr/shared/service_auth.py + http-message-signatures.

    Audience is the configured receiving authority + target URI, not an added
    signature parameter (which would break the existing signing profile).
    Inputs must be the final prepared HTTP target; adapters reject ambiguities.
    """
    parsed = urlsplit(target_uri)
    if parsed.netloc != authority or parsed.scheme != "https" or parsed.fragment or parsed.username or parsed.password:
        raise ContractRefusal(ErrorCode.AUTH_INVALID)
    for token in (nonce, key_id, site, purpose, authority, target_uri):
        if not token.isascii() or any(ord(c) < 32 or ord(c) > 126 for c in token):
            raise ContractRefusal(ErrorCode.AUTH_INVALID)
    if not 16 <= len(nonce) <= 128 or not 1 <= len(key_id) <= 128 or not created <= expires <= created + 300:
        raise ContractRefusal(ErrorCode.AUTH_INVALID)
    def sf_string(value: str) -> str:
        return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'
    digest = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
    values = (method.upper(), authority, target_uri, f"sha-256=:{digest}:", "1", purpose, site, routing_claim(owner), routing_claim(channel))
    components = " ".join(sf_string(c) for c in COVERED_COMPONENTS)
    params = (f"({components});created={created};keyid={sf_string(key_id)};alg=\"hmac-sha256\";expires={expires}"
              f";nonce={sf_string(nonce)};tag=\"raven-s2s-v1\"")
    return "\n".join([*(f'{sf_string(c)}: {v}' for c, v in zip(COVERED_COMPONENTS, values, strict=True)), f'"@signature-params": {params}'])


def hmac_signature(canonical: str, test_key: bytes) -> str:
    """Base64 HMAC-SHA256 of UTF-8 canonical bytes, without a trailing newline."""
    return base64.b64encode(hmac.new(test_key, canonical.encode("utf-8"), hashlib.sha256).digest()).decode("ascii")


def qdrant_filter(scope: Any) -> dict:
    """Reference OR-of-ANDs: no Cartesian expansion of independent field lists."""
    return {"must": [{"key": "site", "match": {"value": scope.site}}], "should": [
        {"must": [{"key": k, "match": {"value": v}} for k, v in t.model_dump(mode="json").items()]}
        for t in scope.any_of
    ]}


def validate_control_principal(request: ControlRequest, *, site: str, purpose: str, owner: str | None, channel: str | None) -> None:
    if request.site != site or request.purpose != purpose:
        raise ContractRefusal(ErrorCode.PURPOSE_DENIED)
    if purpose == "library-admin":
        if owner is not None or channel is not None:
            raise ContractRefusal(ErrorCode.PURPOSE_DENIED)
        return
    if not owner or not channel:
        raise ContractRefusal(ErrorCode.NOT_AUTHORIZED)
    for event in request.events:
        binding = event.job.binding if event.type == "submit" else event.decision.binding if event.type == "decision" else event.receipt.binding
        if (binding.site, binding.owner_pseudonym, binding.channel_id) != (site, owner, channel):
            raise ContractRefusal(ErrorCode.NOT_AUTHORIZED)


def validate_response_binding(response: Any, *, request: ControlRequest, request_body: bytes, owner: str | None, channel: str | None) -> None:
    if response.site != request.site or response.poll_nonce != request.poll_nonce or response.request_digest != sha256(request_body):
        raise ContractRefusal(ErrorCode.RESPONSE_MISMATCH)
    submitted = {(e.event_id, e.idempotency_key) for e in request.events}
    if {(a.event_id, a.idempotency_key) for a in response.acks} != submitted or len(response.acks) != len(submitted):
        raise ContractRefusal(ErrorCode.RESPONSE_MISMATCH)
    for event in response.events:
        if (event.binding.site, event.binding.owner_pseudonym, event.binding.channel_id) != (request.site, owner, channel):
            raise ContractRefusal(ErrorCode.RESPONSE_MISMATCH)


def parse_json(body: bytes) -> Any:
    def object_pairs(pairs: list[tuple[str, Any]]) -> dict:
        result: dict = {}
        for key, value in pairs:
            if key in result:
                raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
            result[key] = value
        return result
    def reject_number(_value: str) -> None:
        raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
    try:
        return json.loads(body.decode("utf-8"), object_pairs_hook=object_pairs, parse_float=reject_number, parse_constant=reject_number)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ContractRefusal(ErrorCode.INVALID_CONTRACT) from exc


def validate_response_bytes(body: bytes) -> ControlResponse:
    if len(body) > CONTROL_BYTES:
        raise ContractRefusal(ErrorCode.SIZE_LIMIT)
    return ControlResponse.model_validate(parse_json(body))
