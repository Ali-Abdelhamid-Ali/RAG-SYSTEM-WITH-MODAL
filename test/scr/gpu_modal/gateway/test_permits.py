import hashlib
import json
from dataclasses import replace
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


def test_generation_rewrite_sends_deterministic_sampling_defaults_and_settings_override():
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=MemoryPermitConsumer(),
                              result_sealer=SyntheticResultSealer())) as client:
        assert client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body()).status_code == 200
    sent = json.loads(next(request for request in requests if request.method == 'POST').content)
    assert {key: sent[key] for key in ('max_tokens', 'temperature', 'top_p', 'top_k', 'stream')} == {
        'max_tokens': 512, 'temperature': 0.0, 'top_p': 1.0, 'top_k': -1, 'stream': False,
    }

    requests = []
    settings = replace(_gateway_settings(), generation_temperature=0.25, generation_top_p=0.9, generation_top_k=10)
    with TestClient(create_app(settings, transport=_transport(requests), permit_consumer=MemoryPermitConsumer(),
                              result_sealer=SyntheticResultSealer())) as client:
        assert client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body()).status_code == 200
    sent = json.loads(next(request for request in requests if request.method == 'POST').content)
    assert {key: sent[key] for key in ('temperature', 'top_p', 'top_k')} == {'temperature': 0.25, 'top_p': 0.9, 'top_k': 10}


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

    # The integrated contract is authoritative; a sibling WP worktree can be
    # stale after an approved cross-package contract extension.
    source = Path(__file__).resolve().parents[4] / 'contracts/assistant_v2/models.py'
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


def test_gateway_observations_are_bound_into_sealed_metadata_without_inventing_platform_ids(caplog):
    body = inference_body(prompt='EVIDENCE_PRIVATE_PROMPT_CANARY')
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=MemoryPermitConsumer(),
                              result_sealer=SyntheticResultSealer())) as client:
        response = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
        readiness = client.get('/readyz', headers=_auth_headers()).json()
    assert response.status_code == 200
    provenance = response.json()['provenance']
    assert response.json()['result_id'] == body['request_id']
    assert provenance['gateway_request_id'] == response.headers['x-request-id']
    assert provenance['permit_id'] == body['permit']['permit_id']
    assert provenance['model_digest'] == body['manifest']['pins']['model_digest']
    assert provenance['deployment'] == body['manifest']['deployment'] and provenance['upstream_status'] == 200
    assert provenance['execution_id'] is None
    assert readiness['deployment']['content_manifest_sha256'] == provenance['model_digest']
    assert body['prompt'] not in caplog.text and 'synthetic answer' not in caplog.text + response.text


def test_unsigned_legacy_canary_environment_switch_is_absent_and_cannot_inject_faults(monkeypatch, caplog):
    body, unrelated = inference_body(prompt='EVIDENCE_PRIVATE_PROMPT_CANARY'), inference_body()
    monkeypatch.setenv('ASSISTANT_CANARY_REFUSE_REQUEST_ID', body['request_id'])
    requests, consumer = [], MemoryPermitConsumer()
    app = create_app(replace(_gateway_settings(), breaker_failure_threshold=1), transport=_transport(requests), permit_consumer=consumer, result_sealer=SyntheticResultSealer())
    with TestClient(app) as client:
        refused = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
        assert refused.status_code == 200 and sum(r.method == 'POST' for r in requests) == 1
        assert 'x-rag-dispatch-state' not in refused.headers
        assert 'x-rag-fallback' not in refused.headers
        assert all(pool['circuit'] == 'closed' for pool in client.get('/readyz', headers=_auth_headers()).json()['pools'].values())
        assert body['permit']['permit_id'] in consumer.used and not hasattr(app.state, 'canary_refuse_request_id')
        assert client.post('/v1/chat/completions', headers=_auth_headers(), json=unrelated).status_code == 200
    assert sum(r.method == 'POST' for r in requests) == 2
    assert body['prompt'] not in caplog.text + refused.text


@pytest.mark.parametrize('correct_pin', [True, False])
def test_modal_build_wire_pin_is_required_for_dispatch(monkeypatch, correct_pin):
    from scr.gpu_modal.manifest import load_manifest
    from scr.gpu_modal.query_path_inference.image_build import image_pins

    policy = replace(load_manifest(), image_source='modal_build', image_ref='', image_digest='', image_pull_secret='', **image_pins())
    monkeypatch.setattr(permits, 'load_manifest', lambda: policy)
    body = inference_body()
    body['manifest']['pins']['image_digest'] = policy.runtime_image_digest if correct_pin else 'b' * 64
    body['dependency_hash'] = hashlib.sha256(json.dumps(body['manifest'], sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    body['permit']['dependency_hash'] = body['dependency_hash']
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests), permit_consumer=MemoryPermitConsumer(), result_sealer=SyntheticResultSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
    assert result.status_code == (200 if correct_pin else 403)
    assert sum(r.method == 'POST' for r in requests) == (1 if correct_pin else 0)


@pytest.mark.parametrize('minimum,maximum', [(0, 1), (1, 1), (0, 2), (1, 2), (0, 4), (1, 4)])
def test_explicitly_approved_capacity_dispatches(minimum, maximum, monkeypatch):
    from scr.gpu_modal.manifest import load_manifest
    from test.scr.gpu_modal.gateway import wire_helpers

    policy = replace(load_manifest(), min_containers=minimum, max_containers=maximum,
                     cold_start_policy='min0-snapshot-wake', cold_start_approval_version='TEST-capacity-1')
    policy.require_ready()
    monkeypatch.setattr(permits, 'load_manifest', lambda: policy)
    monkeypatch.setattr(wire_helpers, 'load_manifest', lambda: policy)
    requests = []
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests),
                              permit_consumer=MemoryPermitConsumer(), result_sealer=SyntheticResultSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body())
    assert result.status_code == 200
    assert sum(r.method == 'POST' for r in requests) == 1
    deployment = result.json()['manifest']['deployment']
    assert (deployment['min_containers'], deployment['max_containers']) == (minimum, maximum)
    assert deployment['cold_start_approval_version'] == policy.cold_start_approval_version


@pytest.mark.parametrize('patch', [
    {'max_containers': 2}, {'min_containers': 0},
    {'cold_start_approval_version': 'TEST-other-approval'},
    {'cold_start_policy': 'warm-floor', 'cold_start_approval_version': '', 'max_containers': 4},
])
def test_wire_capacity_cannot_override_local_approval_even_with_rehashed_permit(patch, monkeypatch):
    from scr.gpu_modal.manifest import load_manifest
    from test.scr.gpu_modal.gateway import wire_helpers

    policy = replace(load_manifest(), min_containers=1, max_containers=1,
                     cold_start_policy='min0-snapshot-wake', cold_start_approval_version='TEST-capacity-1')
    monkeypatch.setattr(permits, 'load_manifest', lambda: policy)
    monkeypatch.setattr(wire_helpers, 'load_manifest', lambda: policy)
    body = inference_body()
    body['manifest']['deployment'].update(patch)
    body['dependency_hash'] = hashlib.sha256(json.dumps(body['manifest'], sort_keys=True,
        ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
    body['permit']['dependency_hash'] = body['dependency_hash']
    requests = []
    consumer = MemoryPermitConsumer()
    with TestClient(create_app(_gateway_settings(), transport=_transport(requests),
                              permit_consumer=consumer, result_sealer=SyntheticResultSealer())) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
    assert result.status_code == 403
    assert requests == [] and consumer.used == set()


@pytest.mark.parametrize('timing', ['expired', 'future'])
def test_invalid_time_refuses_under_100ms_without_readiness_or_consumption(timing, monkeypatch):
    import time

    body = inference_body()
    now = body['permit']['issued_at_ms']
    body['permit'].update(issued_at_ms=now - 2000 if timing == 'expired' else now + 2000,
                          start_before_ms=now - 1000 if timing == 'expired' else now + 3000)
    requests, consumer = [], MemoryPermitConsumer()
    app = create_app(_gateway_settings(), transport=_transport(requests),
                     permit_consumer=consumer, result_sealer=SyntheticResultSealer())
    async def unavailable(request):
        pytest.fail('invalid permit reached readiness')
    with TestClient(app) as client:
        monkeypatch.setattr(app.state.medmo_readiness, 'ensure_ready', unavailable)
        started = time.perf_counter()
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
        elapsed = time.perf_counter() - started
    assert result.status_code == 410 and elapsed < 0.1
    assert consumer.used == set() and requests == []


def test_unavailable_readiness_keeps_valid_permit_unconsumed(monkeypatch):
    from fastapi import HTTPException

    requests, consumer, readiness = [], MemoryPermitConsumer(), []
    app = create_app(_gateway_settings(), transport=_transport(requests),
                     permit_consumer=consumer, result_sealer=SyntheticResultSealer())
    async def unavailable(request):
        readiness.append(True)
        raise HTTPException(503, 'Generation unavailable')
    with TestClient(app) as client:
        monkeypatch.setattr(app.state.medmo_readiness, 'ensure_ready', unavailable)
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body())
    assert result.status_code == 503 and readiness == [True]
    assert consumer.used == set() and requests == []
