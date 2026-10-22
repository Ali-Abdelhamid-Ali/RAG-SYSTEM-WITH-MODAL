"""Exercise the real pre-upstream seam, consumed permit and pool isolation."""
import httpx
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway.app import create_app
from test.scr.gpu_modal.gateway.test_app import _auth_headers, _gateway_settings
from test.scr.gpu_modal.gateway.wire_helpers import MemoryPermitConsumer, SyntheticResultSealer, inference_body
from test.tools.acceptance_v2.test_deployment_adapters import Setup, private


def test_signed_exact_binding_fault_enters_transport_after_permit_without_changing_shared_breaker(tmp_path, monkeypatch):
    setup = Setup(tmp_path)
    body = inference_body()
    binding = body['manifest']['binding']
    approval = setup.approve('failure', binding=binding)
    from scr.gpu_modal.gateway.acceptance import action_name
    private(setup.dirs['actions'] / action_name('failure', binding), approval.item)
    monkeypatch.setenv('ASSISTANT_GATEWAY_ACCEPTANCE_FILE', setup.config_file)
    sent = []
    def upstream(request):
        sent.append(request)
        return httpx.Response(200, json={'status': 'ready'} if request.method == 'GET' else {'choices': [{'message': {'content': 'synthetic answer'}}]})
    consumer = MemoryPermitConsumer()
    app = create_app(_gateway_settings(), transport=httpx.MockTransport(upstream), permit_consumer=consumer, result_sealer=SyntheticResultSealer())
    with TestClient(app) as client:
        before = {pool: (breaker.state, breaker.consecutive_failures) for pool, breaker in app.state.breakers.items()}
        # App startup precedes authorization; retain the real one-second grant.
        body = inference_body()
        assert body['manifest']['binding'] == binding
        result = client.post('/v1/chat/completions', headers=_auth_headers(), json=body)
        assert result.status_code == 502
        assert 'x-rag-dispatch-state' not in result.headers
        assert body['permit']['permit_id'] in consumer.used
        assert not any(r.method == 'POST' for r in sent)
        assert {pool: (breaker.state, breaker.consecutive_failures) for pool, breaker in app.state.breakers.items()} == before
        # Same approved binding with a fresh permit cannot trigger a second fault.
        another = inference_body()
        assert client.post('/v1/chat/completions', headers=_auth_headers(), json=another).status_code == 200
        assert sum(r.method == 'POST' for r in sent) == 1
    records = setup.gateway.journal.read()
    assert sum(r['event'] == 'transport-failed' and r['fault_injected'] for r in records) == 1
