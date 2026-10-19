
"""Real gateway retry loop over scripted HTTP; no Modal, network or ledger."""
import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from scr.gpu_modal.gateway.config import GatewaySettings
from test.scr.gpu_modal.gateway.wire_helpers import create_app_with_permits


@pytest.mark.parametrize('outcomes,expected_status,expected_counts,expected_retries',[
    ([503,503,200],200,{'503':2,'200':1},2),
    ([503,503,503],503,{'503':3},2),
    ([503,'network'],502,{'503':1,'network_error':1},1),
])
def test_each_upstream_response_is_counted_even_when_retried(monkeypatch,outcomes,expected_status,expected_counts,expected_retries):
    monkeypatch.setenv('RAVEN_EVALUATION_BUDGET_V2_ENABLED','false')
    monkeypatch.delenv('RAVEN_MODEL_COST_LEDGER_PATH',raising=False)
    async def no_sleep(seconds):pass
    monkeypatch.setattr('scr.gpu_modal.gateway.app.asyncio.sleep',no_sleep)
    calls=[]
    async def upstream(request):
        value=outcomes[len(calls)];calls.append(request)
        if value=='network':raise httpx.ConnectError('synthetic transport failure',request=request)
        return httpx.Response(value,json={'data':[]})
    settings=GatewaySettings(api_key='synthetic-key',api_keys=('synthetic-key',),modal_proxy_token='synthetic-proxy',
        medmo_url='https://university--generation.modal.run',embedding_url='http://127.0.0.2:8080',reranker_url='http://127.0.0.3:8080',
        cold_start_retry_budget_seconds=60,cold_start_retry_max_attempts=3)
    def count(status):return REGISTRY.get_sample_value('gateway_upstream_requests_total',{'service':'bge-m3','status':status}) or 0
    def retries():return REGISTRY.get_sample_value('gateway_cold_start_retries_total',{'service':'bge-m3'}) or 0
    before={status:count(status) for status in ['503','200','network_error']};before_retry=retries()
    with TestClient(create_app_with_permits(settings,transport=httpx.MockTransport(upstream))) as client:
        response=client.post('/v1/embeddings',headers={'authorization':'Bearer synthetic-key'},json={'model':'bge-m3','input':['SYNTHETIC telemetry only']})
    assert response.status_code==expected_status
    assert len(calls)==len(outcomes)
    assert {status:count(status)-before[status] for status in before}=={status:expected_counts.get(status,0) for status in before}
    assert retries()-before_retry==expected_retries
