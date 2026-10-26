"""No traces or prompt canaries leave through logs, metrics, or Modal headers."""
import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import generate_latest

from scr import operational_metrics
from test.scr.gpu_modal.gateway.test_app import _auth_headers, _gateway_settings
from test.scr.gpu_modal.gateway.wire_helpers import create_app_with_permits, inference_body


@pytest.mark.parametrize('traceparent', ['00-'+'a'*32+'-'+'b'*16+'-01', '', 'CANARY-injected-trace'])
def test_no_trace_context_is_forwarded_to_modal(traceparent, caplog, capsys):
    canary = 'CANARY_STUDENT_PRIVATE_PROMPT_83d2'
    requests = []
    def upstream(request):
        requests.append(request)
        return httpx.Response(200, json={'status': 'ready'} if request.method == 'GET' else {'choices': [{'message': {'content': 'synthetic answer'}}]})
    with TestClient(create_app_with_permits(_gateway_settings(), transport=httpx.MockTransport(upstream))) as client:
        result = client.post('/v1/chat/completions', headers={**_auth_headers(), 'traceparent': traceparent},
                             json=inference_body(prompt=canary))
        assert result.status_code == 200
        for request in requests:
            assert 'traceparent' not in request.headers and 'tracestate' not in request.headers
            assert 'baggage' not in request.headers
        posted = json.loads(requests[-1].content)
        assert set(posted) == {'model', 'messages', 'max_tokens', 'temperature', 'top_p', 'top_k', 'request_id', 'stream'}
        assert posted['messages'] == [{'role': 'user', 'content': canary}]
    captured = capsys.readouterr()
    assert canary not in caplog.text + captured.out + captured.err + generate_latest().decode()


def test_generation_decoding_log_is_content_free_and_provenance_stays_wire_compatible(monkeypatch):
    answer = 'synthetic answer'
    events = []
    monkeypatch.setattr(operational_metrics, 'observe_safe_event', events.append)

    def upstream(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'status': 'ready'})
        return httpx.Response(200, json={
            'choices': [{'message': {'content': answer}, 'finish_reason': 'length'}],
            'usage': {'prompt_tokens': 42, 'completion_tokens': 7},
        })

    with TestClient(create_app_with_permits(_gateway_settings(), transport=httpx.MockTransport(upstream))) as client:
        response = client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body())
    assert response.status_code == 200
    decoding = next(event for event in events if event['event'] == 'generation_decoding')
    assert {key: decoding[key] for key in ('finish_reason', 'prompt_tokens', 'completion_tokens', 'answer_chars', 'answer_bytes',
                                            'answer_sha256', 'max_tokens', 'temperature', 'top_p', 'top_k')} == {
        'finish_reason': 'length', 'prompt_tokens': 42, 'completion_tokens': 7, 'answer_chars': len(answer),
        'answer_bytes': len(answer.encode()), 'answer_sha256': hashlib.sha256(answer.encode()).hexdigest(),
        'max_tokens': 512, 'temperature': 0.0, 'top_p': 1.0, 'top_k': -1,
    }
    assert answer not in json.dumps(decoding)
    assert set(response.json()['provenance']) == {
        'gateway_request_id', 'permit_id', 'model_id', 'model_digest', 'deployment', 'upstream_status', 'execution_id',
    }


def test_transport_exception_with_prompt_canary_is_redacted(caplog, capsys):
    canary = 'CANARY_HTTP_EXCEPTION_PRIVATE_ae31'
    def upstream(request):
        if request.method == 'GET':
            return httpx.Response(200, json={'status': 'ready'})
        raise httpx.ReadError(canary)
    with TestClient(create_app_with_permits(_gateway_settings(), transport=httpx.MockTransport(upstream))) as client:
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=inference_body(prompt=canary))
        assert result.status_code == 502
        assert canary not in result.text
    captured = capsys.readouterr()
    assert canary not in caplog.text + captured.out + captured.err + generate_latest().decode()


@pytest.mark.parametrize('flag', ['RAG_TRACE_EXPORT_ENABLED', 'LANGSMITH_TRACING', 'LANGCHAIN_TRACING_V2', 'LANGCHAIN_TRACING'])
def test_ambient_trace_enablement_refuses_gateway_startup_before_http(monkeypatch, flag):
    monkeypatch.setenv(flag, 'true')
    def upstream(_request):
        pytest.fail('trace refusal opened an upstream')
    with pytest.raises(RuntimeError, match='profile_disabled'):
        with TestClient(create_app_with_permits(_gateway_settings(), transport=httpx.MockTransport(upstream))):
            pass
