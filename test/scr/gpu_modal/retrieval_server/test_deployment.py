import subprocess
import sys
from types import SimpleNamespace

import pytest

from scr.gpu_modal import prepare_retrieval
from scr.gpu_modal.retrieval_server import modal_server as deployment
from scr.gpu_modal.retrieval_server.config import VOLUME


@pytest.mark.parametrize('pull_secret', ['', 'reranker-registry'])
def test_server_auth_residency_isolation_and_source_pinning(retrieval_manifest, monkeypatch, pull_secret):
    from dataclasses import replace

    retrieval_manifest = replace(retrieval_manifest, image_pull_secret=pull_secret,
        image_ref=('registry.invalid' if pull_secret else 'docker.io') + '/reranker@sha256:' + 'd' * 64)
    monkeypatch.setattr(deployment, 'load_retrieval_manifest', lambda: retrieval_manifest)
    options = deployment.server_options(retrieval_manifest)
    assert {key: options[key] for key in ('gpu', 'min_containers', 'max_containers', 'buffer_containers', 'target_concurrency',
            'max_concurrency', 'compute_region', 'routing_region', 'unauthenticated', 'enable_memory_snapshot', 'include_source')} == dict(
        gpu='L4', min_containers=1, max_containers=2, buffer_containers=0, target_concurrency=1, max_concurrency=1,
        compute_region='eu-west', routing_region='eu-west', unauthenticated=False, enable_memory_snapshot=False, include_source=False)
    mounts, servers = [], []

    class Image:
        @classmethod
        def from_registry(cls, reference, **kwargs):
            assert reference == retrieval_manifest.image_ref
            assert kwargs == ({'secret': ('pull-secret', pull_secret)} if pull_secret else {})
            return cls()
        def add_local_file(self, local, remote, **kwargs):
            mounts.append((local, remote, kwargs))
            return self

    class App:
        def __init__(self, name): assert name == retrieval_manifest.app_name
        def server(self, **kwargs):
            servers.append(kwargs)
            return lambda cls: cls

    sdk = SimpleNamespace(App=App, Image=Image, Secret=SimpleNamespace(from_name=lambda name: ('pull-secret', name)),
                          Volume=SimpleNamespace(from_name=lambda name: name),
                          enter=lambda: (lambda f: f), exit=lambda: (lambda f: f))
    monkeypatch.setitem(sys.modules, 'modal', sdk)
    deployment.build_app()
    assert len(mounts) == 3
    assert all(item[2] == {'copy': False} for item in mounts)
    assert servers[0]['volumes'] == {'/weights/reranker': VOLUME}
    assert 'medmo-model' not in str(servers)
    assert all('TOKEN' not in key for key in servers[0]['env'])


def test_server_discards_child_logs_and_cleans_up(retrieval_manifest, monkeypatch):
    calls, stops = [], []
    process = object()
    monkeypatch.setattr(deployment.subprocess, 'Popen', lambda *a, **k: calls.append((a, k)) or process)
    monkeypatch.setattr(deployment, 'wait_for_server', lambda *_a, **_k: None)
    monkeypatch.setattr(deployment, 'stop_server_process', stops.append)
    server = deployment.Server()
    server.start()
    kwargs = calls[0][1]
    assert kwargs['stdout'] == kwargs['stderr'] == subprocess.DEVNULL
    assert kwargs['env']['HF_HOME'] == kwargs['env']['TMPDIR']
    scratch = server.scratch.name
    server.stop()
    from pathlib import Path
    assert not Path(scratch).exists()
    assert stops == [process]


def test_startup_failure_stops_child(retrieval_manifest, monkeypatch):
    process, stops = object(), []
    monkeypatch.setattr(deployment.subprocess, 'Popen', lambda *a, **k: process)
    monkeypatch.setattr(deployment, 'stop_server_process', stops.append)

    def unavailable(*_a, **_k): raise TimeoutError

    monkeypatch.setattr(deployment, 'wait_for_server', unavailable)
    with pytest.raises(TimeoutError): deployment.Server().start()
    assert stops == [process]


@pytest.mark.parametrize('workspace,url,expected', [('other', 'approved', 'workspace'), ('university', 'wrong', 'origin'),
    ('university', 'approved', None)])
def test_run_account_and_resolved_url_checks(retrieval_manifest, monkeypatch, workspace, url, expected):
    calls = []
    sdk = SimpleNamespace(Workspace=SimpleNamespace(from_context=lambda: SimpleNamespace(name=workspace, hydrate=lambda: None)),
        Server=SimpleNamespace(from_name=lambda *_: SimpleNamespace(get_url=lambda: retrieval_manifest.modal_url if url == 'approved' else 'https://other.invalid')))
    monkeypatch.setitem(sys.modules, 'modal', sdk)
    monkeypatch.setattr(prepare_retrieval, 'prepare', lambda m: calls.append(('prepare', m)))
    monkeypatch.setattr(prepare_retrieval.subprocess, 'run', lambda *a, **k: calls.append(('deploy', a, k)) or SimpleNamespace(returncode=0))
    if expected:
        with pytest.raises(ValueError, match=expected): prepare_retrieval.run(retrieval_manifest)
    else:
        prepare_retrieval.run(retrieval_manifest)
    assert len(calls) == (0 if workspace == 'other' else 2)
