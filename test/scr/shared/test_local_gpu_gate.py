import httpx
import pytest
from scr.shared import local_gpu_gate as gate


def test_disabled_gate_has_no_network(monkeypatch):
    monkeypatch.delenv('RAVEN_LOCAL_GPU_CONTROL_URL', raising=False)
    monkeypatch.setattr(httpx, 'Client', lambda **_: pytest.fail('network'))
    assert gate.local_gpu_ready()


@pytest.mark.parametrize('status,body,ready', [(503, {'ready': True}, False), (200, {'ready': False}, False), (200, {'ready': True}, True)])
def test_controller_must_explicitly_confirm_readiness(monkeypatch, status, body, ready):
    monkeypatch.setenv('RAVEN_LOCAL_GPU_CONTROL_URL', 'http://gpu-control:8090/readyz')
    class Client:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def get(self, url): return httpx.Response(status, json=body)
    monkeypatch.setattr(httpx, 'Client', Client)
    assert gate.local_gpu_ready() is ready


def test_unknown_gate_target_refused(monkeypatch):
    monkeypatch.setenv('RAVEN_LOCAL_GPU_CONTROL_URL', 'https://example.com')
    with pytest.raises(RuntimeError): gate.local_gpu_ready()
