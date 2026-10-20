import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway.app import create_app
from scr.gpu_modal.schedule.state import AdmissionState, ClosedHoursRefusal, closed_hours, drain_evidence, write_state
from test.scr.gpu_modal.gateway.test_app import _auth_headers, _gateway_settings
from test.scr.gpu_modal.gateway.wire_helpers import MemoryPermitConsumer, inference_body

DIGEST = 'a' * 64


@pytest.mark.parametrize('env,expected', [({}, False), ({'GATEWAY_CLOSED_HOURS': 'true'}, True),
    ({'GATEWAY_CLOSED_HOURS': 'false'}, False), ({'GATEWAY_CLOSED_HOURS': 'typo'}, True),
    ({'GATEWAY_SCHEDULE_STATE_FILE': ''}, True), ({'GATEWAY_SCHEDULE_STATE_FILE': '/missing'}, True)])
def test_env_disabled_default_and_fail_closed(env, expected):
    assert closed_hours(environment=env) is expected


def test_state_tamper_staleness_and_pin_mismatch(tmp_path):
    path = tmp_path / 'state'
    env = {'GATEWAY_SCHEDULE_STATE_FILE': str(path), 'GATEWAY_SCHEDULE_SHA256': DIGEST}
    state = AdmissionState(schedule_sha256=DIGEST, phase='open', observed_at=100, valid_until=130)
    write_state(path, state)
    assert not closed_hours(environment=env, now=101)
    assert closed_hours(environment=env, now=99)
    assert closed_hours(environment=env, now=130)
    assert closed_hours(environment={**env, 'GATEWAY_SCHEDULE_SHA256': 'b' * 64}, now=101)
    assert closed_hours(environment={**env, 'GATEWAY_CLOSED_HOURS': 'true'}, now=101)
    write_state(path, state.model_copy(update={'valid_until': 10000}))
    assert closed_hours(environment=env, now=101)
    for raw in ('[]', '{', '{}', '{"phase":"open"}', 'x' * 4097):
        path.write_text(raw)
        assert closed_hours(environment=env, now=101)


def test_drain_evidence_requires_all_workers_fresh_barrier_and_grace(tmp_path):
    path = tmp_path / 'drain'
    good = dict(contract='service-hours-drain-v1', closed_since=100, observed_at=103, all_gateways=True, inflight=0)
    assert not drain_evidence(path, 100, 103, 2)
    path.write_text(json.dumps(good))
    assert drain_evidence(path, 100, 103, 2)
    assert not drain_evidence(path, 99, 103, 2)
    assert not drain_evidence(path, 100, 134, 2)
    for update in (dict(inflight=1), dict(inflight=False), dict(all_gateways=False), dict(observed_at=101),
                   dict(observed_at=104), dict(observed_at='x'), dict(extra='x')):
        path.write_text(json.dumps({**good, **update}))
        assert not drain_evidence(path, 100, 103, 2)
    path.write_text('[]')
    assert not drain_evidence(path, 100, 103, 2)


def test_enabled_manifest_without_gateway_mount_never_serves(approved_manifest, monkeypatch):
    with approved_manifest.open('a') as stream:
        stream.write('\nschedule_enabled = true\nschedule_contract_file = "/etc/assistant/hours.json"\nschedule_contract_sha256 = "' + DIGEST + '"\n')
    monkeypatch.delenv('GATEWAY_SCHEDULE_STATE_FILE', raising=False)
    assert closed_hours()


def test_nonserving_profile_never_admits_even_with_open_state(monkeypatch, tmp_path):
    path = tmp_path / 'state'
    write_state(path, AdmissionState(schedule_sha256=DIGEST, phase='open', observed_at=100, valid_until=130))
    monkeypatch.setenv('ASSISTANT_MODAL_PROFILE', 'non-serving-test')
    assert closed_hours(environment={'GATEWAY_SCHEDULE_STATE_FILE': str(path), 'GATEWAY_SCHEDULE_SHA256': DIGEST}, now=101)


def test_gateway_typed_refusal_auth_validation_no_permit_or_upstream(monkeypatch, caplog):
    monkeypatch.setenv('GATEWAY_CLOSED_HOURS', 'true')
    calls = []
    consumer = MemoryPermitConsumer()
    with TestClient(create_app(_gateway_settings(), permit_consumer=consumer,
                              transport=httpx.MockTransport(lambda r: calls.append(r)))) as client:
        body = inference_body(prompt='private-canary-must-not-log')
        assert client.post('/v1/chat/completions', json=body).status_code == 401
        response = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
        assert response.status_code == 503
        refusal = ClosedHoursRefusal.model_validate(response.json())
        assert refusal.code == 'closed_hours' and not refusal.retryable
        assert refusal.request_id == body['request_id']
        assert response.headers['x-rag-dispatch-state'] == 'not-dispatched'
        assert response.headers['x-rag-refusal-reason'] == 'closed_hours'
        assert response.headers['cache-control'] == 'no-store'
        body['prompt'] = 'tampered'
        assert client.post('/v1/chat/completions', headers=_auth_headers(), json=body).status_code == 403
        # Off-hours readiness never wakes the scale-to-zero Server.
        assert client.get('/health/ready?probe=upstream').status_code == 503
        assert client.get('/healthz').status_code == 200
    assert calls == [] and consumer.used == set()
    assert 'private-canary-must-not-log' not in caplog.text


def test_state_hot_reload_closes_gateway_and_retrieval_still_works(monkeypatch, tmp_path):
    path = tmp_path / 'state'
    monkeypatch.setenv('GATEWAY_SCHEDULE_STATE_FILE', str(path))
    monkeypatch.setenv('GATEWAY_SCHEDULE_SHA256', DIGEST)
    calls = []
    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={'data': []})
    with TestClient(create_app(_gateway_settings(), transport=httpx.MockTransport(upstream))) as client:
        body = inference_body()
        assert client.post('/v1/chat/completions', headers=_auth_headers(), json=body).status_code == 503
        stamp = time.time()
        write_state(path, AdmissionState(schedule_sha256=DIGEST, phase='closed', observed_at=stamp, valid_until=stamp + 30, closed_since=stamp))
        assert client.post('/v1/chat/completions', headers=_auth_headers(), json=body).json()['code'] == 'closed_hours'
        result = client.post('/v1/embeddings', headers=_auth_headers(), json={'model': 'bge-m3', 'input': ['synthetic']})
        assert result.status_code == 200
    assert len(calls) == 1 and calls[0].url.path == '/v1/embeddings'
