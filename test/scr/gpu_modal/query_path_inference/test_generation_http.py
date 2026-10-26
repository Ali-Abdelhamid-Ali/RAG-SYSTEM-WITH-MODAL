import asyncio
from types import SimpleNamespace

import httpx
import pytest

from scr.gpu_modal.query_path_inference import generation_http as module
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.http_server import _validate_chat_payload


def test_generation_child_has_no_ci_credentials_or_persistent_cache(monkeypatch):
    monkeypatch.setenv('MODAL_TOKEN_ID', 'synthetic-ci-id')
    monkeypatch.setenv('MODAL_TOKEN_SECRET', 'synthetic-ci-secret')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'synthetic-foreign-secret')
    environment = module.child_environment('/tmp/generation-test')
    assert not any(k.startswith(('MODAL_', 'AWS_')) for k in environment)
    assert environment['HF_HUB_OFFLINE'] == environment['HF_HUB_DISABLE_TELEMETRY'] == '1'
    assert environment['HF_HOME'] == '/tmp/generation-test'
    command = module.generation_command(QueryPathSettings.from_env({}), module.Path('/weights/model'))
    assert '--disable-radix-cache' in command
    assert '--enable-log-requests' not in command and '--enable-metrics' not in command
    assert command[command.index('--served-model-name')+1] == 'medmo-8b-fp8'


@pytest.mark.parametrize('model', ['medmo-8b-fp8', 'medmo_8b_fp8'])
def test_generation_only_lifecycle_and_legacy_model_mapping(monkeypatch, model):
    events = []
    async_client = httpx.AsyncClient
    class Client:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def get(self, path, **kwargs):
            return httpx.Response(200)
        async def post(self, path, json):
            assert path == '/v1/chat/completions'
            assert json['model'] == 'medmo-8b-fp8'
            assert {key: json[key] for key in ('temperature', 'top_p', 'top_k')} == {
                'temperature': 0.0, 'top_p': 1.0, 'top_k': -1,
            }
            events.append('generate')
            return httpx.Response(200, json={'choices': []})
    def verify(*args, **kwargs):
        assert kwargs['expected_sha256'] and kwargs['deadline'] > module.time.monotonic()
        events.append('verified')
    monkeypatch.setattr(module, 'verify_model_content', verify)
    monkeypatch.setattr(module, 'prepare_vision_overlay', lambda *args: None)
    def spawn(*args, **kwargs):
        assert kwargs['stdout'] is module.subprocess.DEVNULL and kwargs['stderr'] is module.subprocess.DEVNULL
        events.append('spawn')
        return SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(module.subprocess, 'Popen', spawn)
    monkeypatch.setattr(module, 'wait_for_server', lambda *a, **k: events.append('ready'))
    monkeypatch.setattr(module, 'stop_server_process', lambda *a: events.append('stop'))
    monkeypatch.setattr(module.httpx, 'AsyncClient', lambda **kwargs: Client())
    app = module.create_app()
    async def scenario():
        async with app.router.lifespan_context(app):
            async with async_client(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                assert (await client.get('/readyz')).status_code == 200
                body = {'model': model, 'messages': [{'role': 'user', 'content': 'synthetic question'}],
                        'temperature': 0.0, 'top_p': 1.0, 'top_k': -1}
                assert (await client.post('/v1/chat/completions', json=body)).status_code == 200
                for route in ('/v1/embeddings', '/v1/hybrid/embeddings', '/v1/rerank'):
                    assert (await client.post(route, json={})).status_code == 404
                assert (await client.post('/v1/chat/completions', json={**body, 'stream': True})).status_code == 400
                assert (await client.post('/v1/chat/completions', json={**body, 'tools': []})).status_code == 400
    asyncio.run(scenario())
    assert events == ['verified', 'spawn', 'ready', 'generate', 'stop']


def test_non_serving_profile_refuses_inference(monkeypatch):
    monkeypatch.setenv('ASSISTANT_MODAL_PROFILE', 'non-serving-test')
    app = module.create_app()
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            assert (await client.post('/v1/chat/completions', json={})).status_code == 503
    asyncio.run(scenario())


def test_entrypoint_disables_core_dumps_and_request_access_logs(monkeypatch):
    import uvicorn
    recorded = {}
    monkeypatch.setattr(module.resource, 'setrlimit', lambda kind, bounds: recorded.update(core=(kind, bounds)))
    monkeypatch.setattr(module, 'create_app', lambda: object())
    monkeypatch.setattr(uvicorn, 'run', lambda app, **kwargs: recorded.update(server=kwargs))
    module.main()
    assert recorded['core'] == (module.resource.RLIMIT_CORE, (0, 0))
    assert recorded['server']['access_log'] is False and recorded['server']['log_level'] == 'critical'


def test_chat_payload_accepts_and_preserves_gateway_sampling_values():
    body = {'model': 'rag-query-medmo', 'request_id': 'request-1', 'messages': [{'role': 'user', 'content': 'question'}],
            'temperature': 0.0, 'top_p': 1.0, 'top_k': -1, 'stream': False}
    assert asyncio.run(_validate_chat_payload(body, max_new_tokens=512)) is False
    assert {key: body[key] for key in ('temperature', 'top_p', 'top_k')} == {'temperature': 0.0, 'top_p': 1.0, 'top_k': -1}


@pytest.mark.parametrize('key,value', [('temperature', None), ('temperature', -0.1), ('temperature', float('nan')), ('temperature', 2.1),
                                        ('top_p', 0), ('top_p', 1.1), ('top_k', -2), ('top_k', 1.5),
                                        ('n', 1), ('stop', ['stop'])])
def test_chat_payload_rejects_unapproved_or_out_of_range_sampling(key, value):
    body = {'model': 'rag-query-medmo', 'request_id': 'request-1', 'messages': [{'role': 'user', 'content': 'question'}], key: value}
    with pytest.raises(module.HTTPException):
        asyncio.run(_validate_chat_payload(body, max_new_tokens=512))
