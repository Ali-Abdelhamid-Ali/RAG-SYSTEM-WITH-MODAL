import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway import permits
from scr.gpu_modal.gateway.app import create_app
from test.scr.gpu_modal.gateway.test_app import _auth_headers, _gateway_settings
from test.scr.gpu_modal.gateway.wire_helpers import MemoryPermitConsumer, SyntheticResultSealer, inference_body


def _transport(requests):
    def upstream(request):
        requests.append(request)
        return httpx.Response(200, json={'status': 'ready'} if request.method == 'GET' else {'choices': [{'message': {'content': 'synthetic answer'}}]})
    return httpx.MockTransport(upstream)


@pytest.mark.parametrize('field', ['permit', 'manifest', 'dependency_hash', 'prompt_digest', 'contract'])
def test_missing_generation_contract_is_refused_before_upstream(field):
    body = inference_body()
    del body[field]
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=MemoryPermitConsumer(), result_sealer=SyntheticResultSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
    assert result.status_code == 403 and requests == []


@pytest.mark.parametrize('mutate', [
    lambda b: b.update(prompt='swapped'),
    lambda b: b.update(dependency_hash='f'*64),
    lambda b: b['permit'].update(stage='scope', consumer='runner'),
    lambda b: b['permit'].update(consumer='bridge'),
    lambda b: b['permit']['binding'].update(job_id='another-job'),
    lambda b: b['permit']['binding'].update(source_revision=2),
    lambda b: b['permit'].update(policy_version='other-policy'),
    lambda b: b['permit'].update(single_use=False),
    lambda b: b['permit'].update(start_before_ms=b['permit']['issued_at_ms']+1001),
    lambda b: b['manifest']['deployment'].update(workspace_id='other-university'),
    lambda b: b['manifest']['deployment'].update(compute_region='us-east'),
    lambda b: b['manifest']['deployment'].update(routing_region='us-east'),
    lambda b: b['manifest']['deployment'].update(data_class='unapproved'),
    lambda b: b['manifest']['pins'].update(model_digest='f'*64),
    lambda b: b['manifest']['pins'].update(tokenizer_digest='f'*64),
    lambda b: b['manifest']['pins'].update(image_digest='f'*64),
    lambda b: b['manifest']['pins'].update(policy_digest='f'*64),
    lambda b: b['manifest']['pins'].update(template_digest='f'*64),
    lambda b: b.update(stream=True),
    lambda b: b['manifest'].update(profile='extended'),
    lambda b: b.update(tools=[{'type': 'function'}]),
])
def test_tampered_or_unapproved_envelopes_never_dispatch(mutate):
    body = inference_body()
    mutate(body)
    # Recompute an attacker-controlled hash: deployment/pin checks must still deny.
    if body['manifest'] != inference_body()['manifest']:
        wire = body['manifest']
        body['dependency_hash'] = hashlib.sha256(json.dumps(wire, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        body['permit']['dependency_hash'] = body['dependency_hash']
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=MemoryPermitConsumer(), result_sealer=SyntheticResultSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
    assert result.status_code == 403 and requests == []


def test_permit_is_consumed_once_and_replay_never_generates_twice():
    body = inference_body()
    requests = []
    consumer = MemoryPermitConsumer()
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=consumer, result_sealer=SyntheticResultSealer())) as client:
        first = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
        replay = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
    assert first.status_code == 200 and replay.status_code == 403
    assert sum(r.method == 'POST' for r in requests) == 1
    assert body['permit']['permit_id'] in consumer.used


def test_expiry_while_waiting_for_readiness_refuses_at_actual_dispatch(monkeypatch):
    body = inference_body()
    requests = []
    def upstream(request):
        requests.append(request)
        monkeypatch.setattr(permits, 'time', SimpleNamespace(time=lambda: body['permit']['start_before_ms']/1000))
        return httpx.Response(200, json={'status': 'ready'})
    with TestClient(create_app(_gateway_settings(), transport=httpx.MockTransport(upstream), permit_consumer=MemoryPermitConsumer(), result_sealer=SyntheticResultSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
    assert result.status_code == 410
    assert [r.method for r in requests] == ['GET']


def test_missing_durable_consumer_fails_closed():
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), result_sealer=SyntheticResultSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body())
    assert result.status_code == 503
    assert not any(r.method == 'POST' for r in requests)


def test_consumer_failure_does_not_leak_private_error(caplog):
    class BrokenConsumer:
        async def consume(self, *args, **kwargs):
            raise RuntimeError('CANARY_PRIVATE_SQL_PARAMETERS')
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=BrokenConsumer(), result_sealer=SyntheticResultSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body())
    assert result.status_code == 403
    assert 'CANARY_PRIVATE_SQL_PARAMETERS' not in caplog.text + result.text
    assert not any(r.method == 'POST' for r in requests)


def test_missing_result_sealer_refuses_before_consuming_permit():
    requests = []
    consumer = MemoryPermitConsumer()
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=consumer)) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body())
    assert result.status_code == 503 and consumer.used == set()
    assert not any(r.method == 'POST' for r in requests)


def test_generation_returns_only_ciphertext_result():
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=MemoryPermitConsumer(),
                              result_sealer=SyntheticResultSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body())
    assert result.status_code == 200
    wire = result.json()
    assert wire['type'] == 'result' and wire['algorithm'] == 'AES-256-GCM'
    assert wire['ciphertext_b64'] and 'choices' not in wire and 'prompt' not in wire


def test_sealer_failure_redacts_output_and_never_retries(caplog):
    class BrokenSealer:
        def seal(self, **kwargs):
            raise RuntimeError('CANARY_GENERATED_PRIVATE_ANSWER')
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=MemoryPermitConsumer(),
                              result_sealer=BrokenSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body())
    assert result.status_code == 503
    assert 'CANARY_GENERATED_PRIVATE_ANSWER' not in result.text + caplog.text
    assert sum(r.method == 'POST' for r in requests) == 1


def test_wire_snapshot_matches_wp1_contract_when_available():
    import ast
    from pathlib import Path

    from scr.gpu_modal.gateway import assistant_v2

    source = Path(__file__).resolve().parents[4].parent / 'wp1-contracts/contracts/assistant_v2/models.py'
    if not source.exists():
        pytest.skip('WP1 worktree not available; snapshot is packaged independently')
    ours = {node.name: ast.dump(node, include_attributes=False) for node in ast.parse(Path(assistant_v2.__file__).read_text()).body
            if isinstance(node, ast.ClassDef)}
    theirs = {node.name: ast.dump(node, include_attributes=False) for node in ast.parse(source.read_text()).body
              if isinstance(node, ast.ClassDef)}
    assert ours and all(theirs[name] == node for name, node in ours.items())


@pytest.mark.parametrize('raw', [b'{"contract":"assistant-v2","contract":"assistant-v2"}',
                                 b'{"max_output_tokens":1.0}', b'{"deadline_ms":NaN}'])
def test_ambiguous_inference_json_is_refused_without_dispatch(raw):
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests))) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), content=raw)
    assert result.status_code == 400 and requests == []


def test_permit_binds_the_exact_assembled_prompt_not_only_its_dependencies():
    body = inference_body()
    body['prompt'] = 'swapped assembled prompt'
    body['prompt_digest'] = hashlib.sha256(body['prompt'].encode()).hexdigest()
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests))) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
    assert result.status_code == 403 and requests == []
