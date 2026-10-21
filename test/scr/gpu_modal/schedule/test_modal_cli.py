import hashlib
import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from scr.gpu_modal.manifest import load_manifest
from scr.gpu_modal.schedule.__main__ import main
from scr.gpu_modal.schedule.modal_capacity import ModalCapacity
from test.scr.gpu_modal.schedule.test_contract import hours


def fake_sdk(monkeypatch, workspace='university', url='https://university--generation.modal.run'):
    calls = []
    settings = SimpleNamespace(min_containers=1, max_containers=4, buffer_containers=0, target_concurrency=1, scaledown_window=600)
    server = SimpleNamespace(get_url=lambda: url, autoscaler=SimpleNamespace(
        settings=lambda: settings, update=lambda **kw: calls.append(kw)))
    def from_name(*args, **kw):
        calls.append((args, kw))
        return server
    monkeypatch.setitem(sys.modules, 'modal', SimpleNamespace(Server=SimpleNamespace(from_name=from_name),
        Workspace=SimpleNamespace(from_context=lambda: SimpleNamespace(hydrate=lambda: None, name=workspace))))
    return calls, settings


def adapter(tmp_path):
    return ModalCapacity(load_manifest(), workspace='university', environment='production',
                         proxy_token_file=tmp_path / 'proxy', drain_file=tmp_path / 'drain', drain_grace_seconds=2)


def test_sdk_targets_approved_server_and_updates_only_floor(monkeypatch, tmp_path):
    calls, settings = fake_sdk(monkeypatch)
    capacity = adapter(tmp_path)
    assert capacity.minimum() == 1
    capacity.scale(0)
    capacity.scale(1)
    assert calls == [(('university-assistant-generation-prod', 'Server'), {'environment_name': 'production'}),
                     {'min_containers': 0, 'scaledown_window': 600}, {'min_containers': 1, 'scaledown_window': 600}]
    settings.max_containers = 5
    with pytest.raises(ValueError, match='autoscaler'):
        capacity.minimum()
    with pytest.raises(ValueError):
        capacity.scale(2)


@pytest.mark.parametrize('workspace,url', [('personal', 'https://university--generation.modal.run'),
                                         ('university', 'https://university--different.modal.run')])
def test_wrong_active_workspace_or_url_cannot_scale(monkeypatch, tmp_path, workspace, url):
    calls, _ = fake_sdk(monkeypatch, workspace, url)
    with pytest.raises(ValueError):
        adapter(tmp_path)
    assert not any(isinstance(c, dict) for c in calls)


def test_authenticated_readiness_uses_existing_generation_health_route(monkeypatch, tmp_path):
    fake_sdk(monkeypatch)
    capacity = adapter(tmp_path)
    capacity.proxy_token_file.write_text('synthetic-proxy-token')
    calls = []
    def upstream(request):
        calls.append(request)
        assert request.method == 'GET' and request.url.path == '/health'
        assert request.headers['authorization'] == 'Bearer synthetic-proxy-token'
        return httpx.Response(200, json={'status': 'ready'})
    real_client = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kw: real_client(**kw, transport=httpx.MockTransport(upstream)))
    assert capacity.ready()
    assert len(calls) == 1


def test_manifest_additive_fields_default_and_nonserving_guard(monkeypatch, tmp_path):
    policy = load_manifest()
    assert not policy.schedule_enabled and policy.min_containers == 1
    for change in (dict(schedule_enabled=True), dict(schedule_enabled='true'), dict(schedule_contract_file='/tmp/hours'),
                   dict(schedule_contract_sha256='a' * 64)):
        with pytest.raises(ValueError):
            replace(policy, **change).validate()
    fake_sdk(monkeypatch)
    with pytest.raises(ValueError, match='production'):
        ModalCapacity(replace(policy, profile='non-serving-test', min_containers=0), workspace='university',
                      environment='production', proxy_token_file=tmp_path / 'proxy', drain_file=tmp_path / 'drain', drain_grace_seconds=2)


def test_cli_offline_plan_and_fail_closed_configuration(approved_manifest, tmp_path, monkeypatch, capsys):
    path = tmp_path / 'hours.json'
    path.write_text(hours().model_dump_json())
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with approved_manifest.open('a') as stream:
        stream.write(f'\nschedule_enabled = true\nschedule_contract_file = {json.dumps(str(path))}\nschedule_contract_sha256 = "{digest}"\n')
    # Planning must not even import Modal or create state/lock files.
    monkeypatch.setitem(sys.modules, 'modal', None)
    args = ['--state-file', str(tmp_path / 'state')]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)['dry_run'] is True
    assert not (tmp_path / 'state').exists()
    assert main([*args, '--apply']) == 2
    assert json.loads(capsys.readouterr().out) == {'error': 'schedule_configuration_refused'}
    path.write_text('unapproved contract changes')
    assert main(args) == 2


@pytest.mark.parametrize('target,maximum', [(1, 2), (2, 2), (2, 4), (4, 4)])
def test_concurrency_comes_from_manifest(monkeypatch, tmp_path, target, maximum):
    _, settings = fake_sdk(monkeypatch)
    settings.target_concurrency = target
    from scr.gpu_modal.schedule.contract import ServiceHours

    policy = replace(load_manifest(), target_concurrency=target, max_concurrency=maximum)
    approved_hours = ServiceHours(target_concurrency=target, max_concurrency=maximum, approval_version='capacity-1')
    capacity = ModalCapacity(policy, workspace='university', environment='production',
        proxy_token_file=tmp_path / 'proxy', drain_file=tmp_path / 'drain', drain_grace_seconds=2, hours=approved_hours)
    assert capacity.minimum() == 1
    settings.target_concurrency = 3
    with pytest.raises(ValueError, match='autoscaler'):
        capacity.minimum()


def test_scaledown_drift_refused_even_when_floor_already_zero(monkeypatch, tmp_path):
    _, settings = fake_sdk(monkeypatch)
    capacity = adapter(tmp_path)
    settings.min_containers = 0
    settings.scaledown_window = 1200
    with pytest.raises(ValueError, match='autoscaler'):
        capacity.minimum()


def test_schedule_mismatched_concurrency_refused_before_sdk(monkeypatch, tmp_path):
    calls, _ = fake_sdk(monkeypatch)
    with pytest.raises(ValueError, match='concurrency'):
        ModalCapacity(replace(load_manifest(), target_concurrency=2, max_concurrency=2),
                      workspace='university', environment='production', proxy_token_file=tmp_path / 'proxy',
                      drain_file=tmp_path / 'drain', drain_grace_seconds=2)
    assert calls == []


def test_baseline0_controller_accepts_approved_on_demand_capacity(monkeypatch, tmp_path):
    calls, settings = fake_sdk(monkeypatch)
    policy = replace(load_manifest(), min_containers=0, max_containers=1,
                     cold_start_policy='min0-snapshot-wake', cold_start_approval_version='cost-1')
    capacity = ModalCapacity(policy, workspace='university', environment='production',
                             proxy_token_file=tmp_path / 'proxy', drain_file=tmp_path / 'drain', drain_grace_seconds=2)
    settings.min_containers = 0
    settings.max_containers = 1
    assert capacity.minimum() == 0
    capacity.scale(0)
    assert calls[-1] == {'min_containers': 0, 'scaledown_window': 600}
