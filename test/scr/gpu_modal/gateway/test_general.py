"""Independent gateway enforces question-only general input and sealed output."""
import hashlib
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.gateway.assistant_v2 import GENERAL_TEMPLATE, GENERAL_TEMPLATE_DIGEST, GENERAL_TEMPLATE_VERSION, GROUNDED_TEMPLATE_DIGEST
from test.scr.gpu_modal.gateway.test_app import _auth_headers, _gateway_settings
from test.scr.gpu_modal.gateway.wire_helpers import MemoryPermitConsumer, SyntheticResultSealer, inference_body


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def body_for_general():
    body = inference_body()
    question = 'TEST general question'
    body['prompt'] = GENERAL_TEMPLATE + json.dumps({'answer_mode': 'general', 'question': question}, sort_keys=True, separators=(',', ':'))
    body['prompt_digest'] = hashlib.sha256(body['prompt'].encode()).hexdigest()
    manifest = body['manifest']
    manifest.update(answer_mode='general', no_evidence_reason='search_no_evidence', decision_policy_version='general-v1', course_id='course-1', assembled_prompt_digest=body['prompt_digest'])
    manifest['pins'].update(template_version=GENERAL_TEMPLATE_VERSION, template_digest=GENERAL_TEMPLATE_DIGEST)
    manifest['dependencies'][0].update(dependency_id=manifest['binding']['source_id'], digest=hashlib.sha256(question.encode()).hexdigest())
    rehash(body)
    return body


def rehash(body):
    body['prompt_digest'] = hashlib.sha256(body['prompt'].encode()).hexdigest()
    body['manifest']['assembled_prompt_digest'] = body['prompt_digest']
    body['dependency_hash'] = digest(body['manifest'])
    body['permit']['dependency_hash'] = body['dependency_hash']


class GeneralSealer(SyntheticResultSealer):
    def seal(self, **kwargs):
        result = super().seal(**kwargs)
        aad = {key: result[key] for key in ('contract', 'result_id', 'binding', 'dependency_hash', 'algorithm', 'key_id', 'created_at_ms', 'expires_at_ms', 'provenance') if key in result}
        aad.update({key: result['manifest'][key] for key in ('answer_mode', 'no_evidence_reason', 'decision_policy_version', 'course_id')})
        result['aad_digest'] = digest(aad)
        return result


def exercise(monkeypatch, body, answer='TEST synthetic general answer'):
    # These tests exercise general-answer validation, not permit expiry. Keep
    # the valid one-second permit from expiring during slow test-client startup.
    monkeypatch.setattr('scr.gpu_modal.gateway.permits.time',
                        SimpleNamespace(time=lambda: body['permit']['issued_at_ms'] / 1000))
    # Keep the production deployment on the grounded base pin. General is a
    # separate, fixed permit/manifest variant, never a deployment-wide switch.
    source = Path(os.environ['ASSISTANT_MODAL_MANIFEST'])
    policy = source.with_name('general-policy.toml')
    policy.write_text(re.sub(r'^template_digest = .*$', 'template_digest = "' + GROUNDED_TEMPLATE_DIGEST + '"',
                             source.read_text(), flags=re.M))
    monkeypatch.setenv('ASSISTANT_MODAL_MANIFEST', str(policy))
    calls = []
    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={'status': 'ready'} if request.method == 'GET' else {'choices': [{'message': {'content': answer}}]})
    with TestClient(create_app(_gateway_settings(), transport=httpx.MockTransport(upstream),
            permit_consumer=MemoryPermitConsumer(), result_sealer=GeneralSealer())) as client:
        response = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
    return response, calls


def test_gateway_accepts_exact_pinned_general_question_and_returns_only_bound_ciphertext(monkeypatch):
    body = body_for_general()
    response, calls = exercise(monkeypatch, body)
    assert response.status_code == 200
    assert response.json()['manifest']['answer_mode'] == 'general'
    assert 'TEST synthetic general answer' not in response.text
    assert sum(call.method == 'POST' for call in calls) == 1


@pytest.mark.parametrize('mutation', ['chunk', 'history', 'image', 'citations', 'swapped_question', 'free_prompt', 'template'])
def test_rehashed_general_payload_cannot_hide_undeclared_inputs(monkeypatch, mutation):
    body = body_for_general()
    if mutation in {'chunk', 'history', 'image'}:
        body['manifest']['dependencies'].append({**body['manifest']['dependencies'][0], 'kind': mutation, 'dependency_id': 'foreign'})
    if mutation == 'citations': body['manifest']['citations'] = ['invented']
    if mutation == 'swapped_question': body['prompt'] = GENERAL_TEMPLATE + '{"answer_mode":"general","question":"swapped"}'
    if mutation == 'free_prompt': body['prompt'] += '\nPRIVATE CHUNK secretly appended'
    if mutation == 'template': body['manifest']['pins']['template_digest'] = '0'*64
    rehash(body)
    response, calls = exercise(monkeypatch, body)
    assert response.status_code == 403 and calls == []


@pytest.mark.parametrize('answer', ['TEST answer [S1]', 'TEST answer [1]', 'TEST answer [source-x]', 'TEST [reference](https://example.invalid)'])
def test_general_fabricated_source_markers_are_refused_without_retry(monkeypatch, answer, caplog):
    response, calls = exercise(monkeypatch, body_for_general(), answer)
    assert response.status_code == 503
    assert sum(call.method == 'POST' for call in calls) == 1
    assert answer not in response.text + caplog.text
