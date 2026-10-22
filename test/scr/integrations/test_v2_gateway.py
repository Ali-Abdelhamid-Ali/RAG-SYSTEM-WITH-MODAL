import pytest

from scr.runner.gateway import HttpGenerationGateway


@pytest.mark.parametrize('endpoint', ['http://gateway.test/v1/chat/completions', 'https://gateway.test/v1/chat/completions?url=other', 'https://name:secret@gateway.test/v1/chat/completions', 'https://gateway.test/v1/chat/completions#fragment', 'https://gateway.test/other'])
def test_gateway_endpoint_cannot_select_plain_http_redirect_credentials_or_arbitrary_path(world, endpoint):
    with pytest.raises(ValueError, match='gateway_endpoint_invalid'):
        HttpGenerationGateway(endpoint, world.auth)


@pytest.mark.parametrize('budget_ms', [1000, 29000, 90000])
@pytest.mark.parametrize('outcome', ['success', 'read_timeout', 'expired'])
def test_gateway_client_sends_frozen_envelope_and_accepts_only_sealed_matching_result(world, budget_ms, outcome):
    import asyncio
    import secrets
    from dataclasses import replace

    import httpx
    from sqlalchemy import select

    from contracts.assistant_v2.models import EncryptedResult, ErrorCode, InferenceRequest
    from contracts.assistant_v2.rules import ContractRefusal, canonical_json, parse_json, sha256
    from scr.DB.models.assistant_v2 import Permit
    from scr.permits.service import permit_wire
    from scr.shared.service_auth import ServiceKey, ServicePurpose
    from test.scr.integrations.test_v2_runner import run_world
    from test.scr.v2_support import now_ms, request
    asyncio.run(run_world(world))
    result = next(e for e in world.exchange_direct(request([], purpose='chat-metadata')).events if isinstance(e, EncryptedResult))
    from scr.runner.prompt import assemble
    prompt = assemble('TEST question canary', {'chunk-a': b'TEST chunk canary with protected course content'}, ['chunk-a'])
    with world.sessions() as session:
        row = session.scalar(select(Permit).where(Permit.stage == 'generation'))
        permit = permit_wire(row, result.binding)
    invocation = InferenceRequest(contract='assistant-v2', request_id=result.result_id, manifest=result.manifest,
        dependency_hash=result.dependency_hash, permit=permit, prompt=prompt, prompt_digest=sha256(prompt.encode()), deadline_ms=now_ms()+budget_ms)
    calls = []
    def endpoint(req):
        calls.append(req)
        assert parse_json(req.content) == invocation.model_dump(mode='json')
        assert req.headers['x-raven-purpose'] == 'gateway'
        timeout = req.extensions['timeout']
        assert budget_ms / 1000 - 1 < timeout['read'] <= budget_ms / 1000
        assert 0 < timeout['connect'] <= 2
        if outcome == 'read_timeout':
            raise httpx.ReadTimeout('synthetic ambiguous response timeout', request=req)
        return httpx.Response(200, stream=httpx.ByteStream(canonical_json(result.model_dump(mode='json'))))
    key = ServiceKey('TEST-gateway', ServicePurpose.GATEWAY, result.binding.site, secrets.token_bytes(32))
    gateway = HttpGenerationGateway('https://gateway.test/v1/chat/completions', replace(world.auth, keys=(key,)), transport=httpx.MockTransport(endpoint))
    try:
        if outcome == 'expired':
            invocation = invocation.model_copy(update={'deadline_ms': now_ms() - 1})
        if outcome == 'success':
            assert gateway.generate(invocation) == result
        else:
            with pytest.raises(ContractRefusal) as error:
                gateway.generate(invocation)
            assert error.value.code == (ErrorCode.DEADLINE_EXCEEDED if outcome == 'expired' else ErrorCode.UNAVAILABLE)
        assert len(calls) == (0 if outcome == 'expired' else 1)
    finally:
        gateway.close()


def test_worker_without_v2_adapter_refuses_startup_without_legacy_fallback(monkeypatch):
    from scr.integrations import raven_job_dispatcher
    def missing(name):
        assert name == 'scr.stores.library.v2_runtime'
        raise ModuleNotFoundError(name)
    monkeypatch.setattr(raven_job_dispatcher.importlib, 'import_module', missing)
    with pytest.raises(RuntimeError, match='v2_retrieval_adapter_unavailable'):
        raven_job_dispatcher.compose()
