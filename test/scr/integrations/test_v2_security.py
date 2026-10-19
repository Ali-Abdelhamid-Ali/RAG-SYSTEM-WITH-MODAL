"""Structural egress boundary and runtime content-free failure logging."""
import ast
import json
from pathlib import Path

import pytest

from scr.observability import log_metric
from test.scr.v2_support import envelope, event_for, request

ROOT = Path(__file__).resolve().parents[3]


def test_no_backend_module_references_native_rpc_or_university_base_setting():
    files = [path for path in (ROOT / 'scr').rglob('*.py')
             if not {'stores', 'gpu_modal', '__pycache__', 'build'} & set(path.relative_to(ROOT / 'scr').parts)]
    assert len(files) > 30
    for path in files:
        source = path.read_text()
        assert '/api/method/' not in source, path
        for forbidden in ('RAVEN_BRIDGE_CALLBACK_URL', 'RAVEN_LIBRARY_IDENTITY_URL', 'FRAPPE_BASE_URL', 'BRIDGE_BASE_URL'):
            assert forbidden not in source, path


def test_every_retired_native_client_and_browser_module_is_physically_absent():
    paths = json.loads((ROOT / 'test/scr/fixtures/v2_retired_modules.json').read_text())
    assert len(paths) > 20
    assert all(not (ROOT / path).exists() for path in paths)


def test_validation_and_dependency_failures_do_not_log_prompts_chunks_or_tokens(world, caplog, monkeypatch):
    caplog.set_level('INFO')
    def fail(*args, **kwargs):
        raise RuntimeError('TEST prompt/chunk/token canary private student bytes')
    monkeypatch.setattr(world.exchange, 'exchange', fail)
    response = world.send(request([event_for(envelope())]))
    assert response.status_code == 503
    assert response.json()['code'] == 'unavailable'
    log_metric('medmo_gateway', duration_ms=1, prompt='TEST prompt canary', chunk='TEST chunk canary',
               prompt_tokens=1234567, completion_tokens=1234568, total_tokens=1234569)
    for text in ('canary', '1234567', '1234568', '1234569'):
        assert text not in caplog.text and text not in response.text
    assert 'signature' in response.headers


def test_v2_route_handlers_cannot_be_reached_through_an_unsigned_alias(world):
    for path in ('/v2/bridge/control%2f', '/v2/bridge/files/upload-a/parts/000', '/v2/bridge/files/upload-a/parts/100', '/v2/bridge/files/upload-a/parts/-1'):
        method = 'POST' if 'control' in path else 'PUT'
        response = world.client.request(method, path, content=b'{}')
        assert response.status_code in {400, 401, 404, 405}
        assert response.status_code != 500
