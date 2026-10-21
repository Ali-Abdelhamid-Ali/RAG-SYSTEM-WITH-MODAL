"""Synthetic WP1 envelopes; production validators remain active in relay tests."""
import base64
import hashlib
import json
import time
import uuid

from scr.gpu_modal.gateway.app import create_app as gateway_app
from scr.gpu_modal.gateway.assistant_v2 import PromptManifest
from scr.gpu_modal.manifest import load_manifest


class MemoryPermitConsumer:
    def __init__(self):
        self.used = set()

    async def consume(self, permit, **kwargs):
        if permit.permit_id in self.used:
            raise ValueError('already used')
        self.used.add(permit.permit_id)


def create_app_with_permits(*args, **kwargs):
    kwargs.setdefault('permit_consumer', MemoryPermitConsumer())
    kwargs.setdefault('result_sealer', SyntheticResultSealer())
    return gateway_app(*args, **kwargs)


def inference_body(legacy=None, *, prompt='q', stream=False):
    if legacy is not None:
        prompt = json.dumps(legacy.get('messages', 'q'), ensure_ascii=False)
        stream = legacy.get('stream', False)
    policy = load_manifest()
    now = int(time.time() * 1000)
    binding = dict(site='university.invalid', owner_pseudonym='owner-1', channel_id='channel-1',
                   source_id='source-1', source_revision=1, job_id='job-1')
    pins = dict(model_digest=policy.content_manifest_sha256, tokenizer_digest=policy.tokenizer_sha256,
                image_digest=policy.runtime_image_digest, template_version='assistant-a0-v1', template_digest=policy.template_digest,
                policy_version=policy.policy_version, policy_digest=policy.policy_digest,
                embedding_digest='d'*64, reranker_digest='e'*64)
    deployment = dict(workspace_id=policy.workspace, app_id=policy.app_name, deployment_id=policy.deployment_id,
                      compute_region=policy.compute_region, routing_region=policy.routing_region,
                      data_class='academic', approval_version=policy.approval_version,
                      min_containers=policy.min_containers, max_containers=policy.max_containers,
                      cold_start_policy=policy.cold_start_policy,
                      cold_start_approval_version=policy.cold_start_approval_version)
    manifest = PromptManifest(contract='assistant-v2', assembled_prompt_digest=hashlib.sha256(prompt.encode()).hexdigest(), binding=binding, pins=pins, deployment=deployment, dependencies=[
        dict(dependency_id='q-1', kind='question', digest=hashlib.sha256(prompt.encode()).hexdigest(), version=1)])
    wire = manifest.model_dump(mode='json')
    digest = hashlib.sha256(json.dumps(wire, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    return dict(contract='assistant-v2', request_id=uuid.uuid4().hex, manifest=wire, dependency_hash=digest,
                permit=dict(contract='assistant-v2', permit_id=uuid.uuid4().hex, checkpoint_id='checkpoint-1', binding=binding,
                            stage='generation', dependency_hash=digest, policy_version=policy.policy_version,
                            issued_at_ms=now, start_before_ms=now+1000, consumer='gateway', single_use=True),
                prompt=prompt, prompt_digest=hashlib.sha256(prompt.encode()).hexdigest(), stream=stream,
                deadline_ms=now+600000)


class SyntheticResultSealer:
    """Interface fake only: deterministic opaque bytes, no real key or plaintext."""
    def seal(self, *, result_id, manifest, plaintext, now_ms, provenance=None):
        wire = manifest.model_dump(mode='json')
        digest = hashlib.sha256(json.dumps(wire, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        aad = dict(contract='assistant-v2', result_id=result_id, binding=manifest.binding.model_dump(mode='json'),
                   dependency_hash=digest, algorithm='AES-256-GCM', key_id='synthetic-test-only',
                   created_at_ms=now_ms, expires_at_ms=now_ms+60000)
        if provenance is not None:
            aad['provenance'] = provenance.model_dump(mode='json')
        ciphertext = hashlib.sha256(plaintext).digest()
        return dict(**aad, event_id='synthetic-event', manifest=wire,
                    nonce_b64=base64.b64encode(b'0'*12).decode(), ciphertext_b64=base64.b64encode(ciphertext).decode(),
                    ciphertext_digest=hashlib.sha256(ciphertext).hexdigest(),
                    aad_digest=hashlib.sha256(json.dumps(aad, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest())
