"""assistant-v2 generation boundary; consume authority at actual dispatch.

assistant_v2.py mirrors WP1's wire models to keep this image independently
packaged. No schema validation is treated as a native authorization grant.
The injected WP3 consumer must atomically check time, binding and single use.
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import json
import re
import time
from typing import Protocol

from fastapi import HTTPException, Request
from pydantic import ValidationError

from scr.gpu_modal.gateway.assistant_v2 import (
    GENERAL_TEMPLATE,
    GENERAL_TEMPLATE_DIGEST,
    GENERAL_TEMPLATE_VERSION,
    GROUNDED_TEMPLATE_DIGEST,
    GROUNDED_TEMPLATE_VERSION,
    EncryptedResult,
    GenerationProvenance,
    InferenceRequest,
    StagePermit,
)
from scr.gpu_modal.manifest import load_manifest


class PermitConsumer(Protocol):
    async def consume(self, permit: StagePermit, *, binding, stage: str, dependency_hash: str, now_ms: int) -> None: ...


def validate_envelope(request: Request, body: dict) -> dict:
    try:
        if body.get('contract') != 'assistant-v2':
            raise ValueError
        envelope = InferenceRequest.model_validate(body)
        digest = hashlib.sha256(json.dumps(envelope.manifest.model_dump(mode='json'), sort_keys=True,
                                          ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
        if digest != envelope.dependency_hash or hashlib.sha256(envelope.prompt.encode()).hexdigest() != envelope.prompt_digest or envelope.prompt_digest != envelope.manifest.assembled_prompt_digest:
            raise ValueError
        if envelope.manifest.answer_mode == 'general':
            # Exact question-only template: a manifest cannot hide chunks,
            # history, images or invented citations in free-form prompt bytes.
            if (envelope.manifest.pins.template_version != GENERAL_TEMPLATE_VERSION
                    or envelope.manifest.pins.template_digest != GENERAL_TEMPLATE_DIGEST
                    or not envelope.prompt.startswith(GENERAL_TEMPLATE)):
                raise ValueError
            data = parse_inference_json(envelope.prompt[len(GENERAL_TEMPLATE):].encode())
            question = envelope.manifest.dependencies[0]
            if (set(data) != {'answer_mode', 'question'} or data['answer_mode'] != 'general'
                    or not isinstance(data['question'], str)
                    or hashlib.sha256(data['question'].encode()).hexdigest() != question.digest):
                raise ValueError
        elif envelope.manifest.pins.template_version != GROUNDED_TEMPLATE_VERSION:
            raise ValueError
        policy = load_manifest()
        # Disabled mode still checks the typed permit, complete dependency
        # digest, prompt digest and tenant binding. It grants no dispatch and
        # cannot require approvals that the operator has explicitly withheld.
        if request.app.state.settings.generation_mode == 'strict':
            policy.require_ready()
            if envelope.manifest.answer_mode == 'general' and policy.template_digest != GROUNDED_TEMPLATE_DIGEST:
                raise ValueError
            deployment = envelope.manifest.deployment
            pins = envelope.manifest.pins
            if (deployment.workspace_id, deployment.app_id, deployment.deployment_id,
                    deployment.compute_region, deployment.routing_region, deployment.approval_version,
                    deployment.cold_start_policy, deployment.cold_start_approval_version) != (
                    policy.workspace, policy.app_name, policy.deployment_id, policy.compute_region, policy.routing_region, policy.approval_version,
                    policy.cold_start_policy, policy.cold_start_approval_version):
                raise ValueError
            if (deployment.min_containers, deployment.max_containers, deployment.buffer_containers,
                    deployment.target_concurrency, deployment.max_concurrency) != (policy.min_containers,
                    policy.max_containers, policy.buffer_containers, policy.target_concurrency, policy.max_concurrency):
                raise ValueError
            if deployment.data_class not in policy.approved_data_classes:
                raise ValueError
            if (pins.model_id, pins.model_digest, pins.tokenizer_digest, pins.policy_version, pins.policy_digest,
                    pins.image_digest, pins.template_digest) != (policy.model_id, policy.content_manifest_sha256,
                    policy.tokenizer_sha256, policy.policy_version, policy.policy_digest, policy.runtime_image_digest, GENERAL_TEMPLATE_DIGEST if envelope.manifest.answer_mode == 'general' else policy.template_digest):
                raise ValueError
        site = request.app.state.settings.service_auth_site
        if site and envelope.manifest.binding.site != site:
            raise ValueError
        if envelope.stream or policy.profile != 'production' or envelope.manifest.profile != 'a0':
            raise ValueError
    except (ValidationError, ValueError, TypeError):
        raise HTTPException(403, detail={'error': {'message': 'Generation permit or dependencies refused', 'type': 'authorization_error'}}) from None
    request.state.generation_envelope = envelope
    settings = request.app.state.settings
    return {'model': policy.model_id, 'messages': [{'role': 'user', 'content': envelope.prompt}],
            'max_tokens': envelope.max_output_tokens, 'temperature': settings.generation_temperature,
            'top_p': settings.generation_top_p, 'top_k': settings.generation_top_k,
            'request_id': envelope.request_id, 'stream': False}


def validate_before_readiness(request: Request) -> None:
    """Non-consuming local admission; dispatch rechecks time and SQL authority."""
    envelope: InferenceRequest | None = getattr(request.state, 'generation_envelope', None)
    if envelope is None:
        raise HTTPException(403, 'Generation permit is required')
    now = int(time.time() * 1000)
    permit = envelope.permit
    if not permit.issued_at_ms <= now < min(permit.start_before_ms, envelope.deadline_ms):
        raise HTTPException(410, 'Generation permit expired or not yet valid')


async def consume_at_dispatch(request: Request) -> None:
    validate_before_readiness(request)
    envelope = request.state.generation_envelope
    if request.app.state.result_sealer is None:
        raise HTTPException(503, 'Encrypted result sealer unavailable')
    consumer = request.app.state.permit_consumer
    if consumer is None:
        raise HTTPException(503, 'Durable generation permit consumer unavailable')
    try:
        consumed = consumer.consume(envelope.permit, binding=envelope.manifest.binding, stage='generation',
                                    dependency_hash=envelope.dependency_hash, now_ms=int(time.time() * 1000))
        if inspect.isawaitable(consumed):
            await consumed
    except Exception:  # noqa: BLE001 - untrusted adapter errors must never reveal request/SQL content
        # Authority failures never reveal SQL, request or prompt contents.
        raise HTTPException(403, 'Generation permit refused') from None


async def seal_result(request: Request, plaintext: bytes) -> dict:
    """Return only a contract-valid ciphertext result; never queue plaintext."""
    envelope = request.state.generation_envelope
    try:
        if envelope.manifest.answer_mode == 'general' and re.search(
                r'\[(?:[Ss]\d+|\d+|(?:source|chunk|ref)[^\]\n]{0,128})\]|\[[^\]\n]+\]\([^)]+\)',
                plaintext.decode('utf-8'), flags=re.IGNORECASE):
            raise ValueError('general_citation_refused')
        provenance = GenerationProvenance.model_validate(request.state.generation_provenance)
        sealed = request.app.state.result_sealer.seal(result_id=envelope.request_id,
            manifest=envelope.manifest, plaintext=plaintext, now_ms=int(time.time()*1000), provenance=provenance)
        if inspect.isawaitable(sealed):
            sealed = await sealed
        raw = sealed.model_dump(mode='json') if hasattr(sealed, 'model_dump') else sealed
        result = EncryptedResult.model_validate(raw)
        aad = {key: getattr(result, key) for key in ('contract', 'result_id', 'dependency_hash', 'algorithm',
               'key_id', 'created_at_ms', 'expires_at_ms')}
        aad['binding'] = result.binding.model_dump(mode='json')
        if result.provenance is not None:
            aad['provenance'] = result.provenance.model_dump(mode='json')
        if result.manifest.decision_policy_version is not None:
            aad.update({key: getattr(result.manifest, key) for key in
                        ('answer_mode', 'no_evidence_reason', 'decision_policy_version', 'course_id')})
        aad_bytes = json.dumps(aad, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
        if (result.provenance != provenance or result.manifest != envelope.manifest or result.binding != envelope.manifest.binding
                or result.result_id != envelope.request_id or result.dependency_hash != envelope.dependency_hash
                or hashlib.sha256(aad_bytes).hexdigest() != result.aad_digest
                or hashlib.sha256(base64.b64decode(result.ciphertext_b64, validate=True)).hexdigest() != result.ciphertext_digest):
            raise ValueError
        return result.model_dump(mode='json')
    except Exception:  # noqa: BLE001 - sealer failures must never expose model output or key material
        raise HTTPException(503, 'Encrypted result unavailable') from None


def parse_inference_json(body: bytes) -> dict:
    def object_pairs(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('duplicate inference field')
            value[key] = item
        return value
    def reject_number(_value):
        raise ValueError('non-integer inference value')
    return json.loads(body.decode('utf-8'), object_pairs_hook=object_pairs,
                      parse_float=reject_number, parse_constant=reject_number)
