"""Exercise lifecycle and secret/storage failure paths without Docker or network."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location('observability_runtime', ROOT / 'tools/production/observability_runtime.py')
ops = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ops)


@pytest.mark.parametrize('workers', [3, 4])
@pytest.mark.parametrize('service', ['api', 'gateway'])
def test_multiple_workers_require_matching_multiprocess_configuration(service, workers):
    config = {service: {'command': ['uvicorn', 'app:app', '--workers', str(workers)]}}
    with pytest.raises(RuntimeError, match='multiple workers require matching'):
        ops.validate_metrics_workers(config)
    config[service]['environment'] = {'RAG_METRICS_MULTIPROC_DIR': '/run/rag-metrics'}
    with pytest.raises(RuntimeError, match='multiple workers require matching'):
        ops.validate_metrics_workers(config)
    config[service]['environment']['PROMETHEUS_MULTIPROC_DIR'] = '/run/rag-metrics'
    ops.validate_metrics_workers(config)
    config[service]['command'] = f'uvicorn app:app --workers={workers}'
    ops.validate_metrics_workers(config)


def test_single_worker_still_requires_no_multiprocess_configuration():
    ops.validate_metrics_workers({'api': {'command': ['uvicorn', '--workers', '1']}})


def test_prepare_validates_effective_overlay_before_any_mutation(monkeypatch, tmp_path):
    runtime = object.__new__(ops.Runtime)
    runtime.root = tmp_path / 'must-not-exist'
    base = {'services': {'api': {'command': ['uvicorn', '--workers', '4']}}}
    monkeypatch.setattr(ops, 'require_backup', lambda path: None)
    calls = []
    def compose(*args, overlay=True):
        calls.append(overlay)
        return json.dumps(base)
    monkeypatch.setattr(runtime, 'compose', compose)
    with pytest.raises(RuntimeError, match='multiple workers require matching'):
        runtime.prepare()
    assert calls == [False, True]
    assert not runtime.root.exists()


@pytest.fixture
def no_chown(monkeypatch):
    monkeypatch.setattr(ops.os, 'chown', lambda *args: None)
    monkeypatch.setattr(ops, 'UID', os.getuid())


def test_secret_is_idempotent_private_and_never_printed(tmp_path, no_chown, capsys) -> None:
    path = tmp_path / 'secret'
    first = ops.private_file(path)
    assert len(first) == 64
    assert path.stat().st_mode & 0o777 == 0o600
    assert ops.private_file(path) == first
    with pytest.raises(RuntimeError, match='changed'):
        ops.private_file(path, 'different')
    assert capsys.readouterr() == ('', '')


def test_secret_rejects_symlinks_and_loose_permissions(tmp_path, no_chown) -> None:
    target = tmp_path / 'target'
    target.write_text('synthetic-value')
    link = tmp_path / 'link'
    link.symlink_to(target)
    with pytest.raises(RuntimeError):
        ops.private_file(link)
    target.chmod(0o644)
    with pytest.raises(RuntimeError):
        ops.private_file(target)
    assert target.read_text() == 'synthetic-value'


def test_command_failure_withholds_sensitive_output(monkeypatch, capsys) -> None:
    monkeypatch.setattr(ops.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=1, stdout='private', stderr='private'))
    with pytest.raises(RuntimeError) as error:
        ops.run(['docker', 'config'])
    assert 'private' not in str(error.value)
    assert capsys.readouterr() == ('', '')


def test_existing_filesystem_is_not_formatted_or_remounted(tmp_path, no_chown, monkeypatch) -> None:
    (tmp_path / 'disks').mkdir()
    (tmp_path / 'data').mkdir()
    image = tmp_path / 'disks/loki.ext4'
    with image.open('wb') as stream:
        stream.truncate(1024 * 1024)
    calls = []
    def fake_run(args):
        calls.append(args)
        return '/dev/loop7\n' if args[0] == 'findmnt' else f'/dev/loop7: []: ({image})\n'
    monkeypatch.setattr(ops, 'run', fake_run)
    monkeypatch.setattr(ops.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0))
    ops.bounded_filesystem(tmp_path, 'loki', 1)
    ops.bounded_filesystem(tmp_path, 'loki', 1)
    assert {c[0] for c in calls} == {'findmnt', 'losetup'}
    assert (tmp_path / 'data/loki').stat().st_mode & 0o777 == 0o700
    with pytest.raises(RuntimeError, match='size'):
        ops.bounded_filesystem(tmp_path, 'loki', 2)


def test_wrong_storage_mount_is_refused(tmp_path, no_chown, monkeypatch) -> None:
    (tmp_path / 'disks').mkdir()
    (tmp_path / 'data').mkdir()
    image = tmp_path / 'disks/tempo.ext4'
    with image.open('wb') as stream:
        stream.truncate(1024 * 1024)
    monkeypatch.setattr(ops.subprocess, 'run', lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(ops, 'run', lambda args: '/dev/sda1\n' if args[0] == 'findmnt' else '/dev/loop7: elsewhere')
    try:
        with pytest.raises(RuntimeError, match='mount does not belong'):
            ops.bounded_filesystem(tmp_path, 'tempo', 1)
    finally:
        (tmp_path / 'data/tempo').chmod(0o700)


def test_backup_requires_recent_complete_verified_directory(tmp_path, monkeypatch) -> None:
    with pytest.raises(RuntimeError, match='24h'):
        ops.require_backup(tmp_path)
    manifest = tmp_path / 'manifest.json'
    manifest.write_text('{}')
    with pytest.raises(RuntimeError, match='SHA256SUMS'):
        ops.require_backup(tmp_path)
    (tmp_path / 'SHA256SUMS').write_text('synthetic')
    calls = []
    def checksum(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(ops.subprocess, 'run', checksum)
    ops.require_backup(tmp_path)
    assert calls[0][1]['cwd'] == tmp_path
    os.utime(manifest, (time.time() - 90000,) * 2)
    with pytest.raises(RuntimeError, match='24h'):
        ops.require_backup(tmp_path)


def test_lifecycle_up_checks_backup_before_mutation_and_only_prints_tailscale(monkeypatch, tmp_path, capsys) -> None:
    runtime = object.__new__(ops.Runtime)
    runtime.root = tmp_path
    calls = []
    monkeypatch.setattr(ops, 'require_backup', lambda path: calls.append('backup'))
    monkeypatch.setattr(ops, 'check_log_tree', lambda path: calls.append('acl'))
    monkeypatch.setattr(runtime, 'prepare', lambda: calls.append('prepare'))
    monkeypatch.setattr(runtime, 'provision_mysql', lambda: calls.append('mysql'))
    monkeypatch.setattr(runtime, 'check', lambda: calls.append('check'))
    def compose(*args, **kwargs):
        calls.append(args)
        return json.dumps({'services': {'grafana': {'ports': [{'published': '13000'}]}}})
    monkeypatch.setattr(runtime, 'compose', compose)
    runtime.up()
    assert calls[:3] == ['backup', 'prepare', 'mysql']
    assert calls[3] == ('up', '-d', '--no-deps', '--pull', 'never', *ops.MONITORS)
    assert calls[4] == ('up', '-d', '--no-deps', '--pull', 'never', *ops.APPS)
    # No host permission change after up (2026-11-29): Alloy reads the logs as UID 0 without capabilities.
    assert calls[5] == 'check'
    assert 'acl' not in calls
    assert 'Human step (not executed): tailscale serve' in capsys.readouterr().out
    assert not any(isinstance(call, tuple) and 'tailscale' in call for call in calls)


def test_rollback_uses_base_opt_out_and_preserves_volumes(monkeypatch, capsys) -> None:
    runtime = object.__new__(ops.Runtime)
    calls = []
    monkeypatch.setattr(ops, 'require_backup', lambda path: calls.append(('backup',)))
    monkeypatch.setenv('RAG_METRICS_ENABLED', 'true')
    monkeypatch.setenv('RAG_OTEL_EXPORT', 'otlp')
    def compose(*args, **kwargs):
        calls.append((args, kwargs))
        return ''
    monkeypatch.setattr(runtime, 'compose', compose)
    runtime.rollback()
    assert calls[1] == (('up', '-d', '--no-deps', '--pull', 'never', *ops.APPS), {'overlay': False})
    assert calls[2] == (('stop', *ops.MONITORS), {})
    assert calls[3] == (('rm', '-f', *ops.MONITORS), {})
    assert os.environ['RAG_METRICS_ENABLED'] == 'false'
    assert os.environ['RAG_OTEL_EXPORT'] == 'off'
    assert 'retained' in capsys.readouterr().out
    assert '-v' not in str(calls) and 'down' not in str(calls)


def test_mysql_provisioning_has_only_our_database_and_no_password_in_argv(monkeypatch, tmp_path) -> None:
    runtime = object.__new__(ops.Runtime)
    runtime.root = tmp_path
    monkeypatch.setattr(ops, 'private_file', lambda path: 'a' * 64)  # synthetic credential
    calls = []
    monkeypatch.setattr(runtime, 'compose', lambda *args, **kwargs: calls.append((args, kwargs)))
    runtime.provision_mysql()
    args, kwargs = calls[0]
    assert 'mariadb-rag' in args and kwargs['overlay'] is False
    assert 'a' * 64 not in str(args)
    assert 'MAX_USER_CONNECTIONS 3' in kwargs['data']
    assert 'GRANT PROCESS, REPLICATION CLIENT, SELECT' in kwargs['data']
    assert '3306' not in str(args)


def test_shell_syntax_and_unsupported_host_refusal() -> None:
    script = ROOT / 'tools/production/observability_up.sh'
    subprocess.run(['bash', '-n', str(script)], check=True)


def test_health_probe_checks_actual_exporter_values_and_all_scrapes(monkeypatch, capsys) -> None:
    spec = importlib.util.spec_from_file_location('observability_probe', ROOT / 'tools/production/observability_probe.py')
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    monkeypatch.setattr(probe, 'Path', lambda path: SimpleNamespace(read_text=lambda: 'synthetic-metrics-token'))
    monkeypatch.setattr(probe.socket, 'getaddrinfo', lambda *a, **kw: [(None, None, None, None, ('172.30.1.2', 9108))])
    monkeypatch.setattr(probe.ssl, 'create_default_context', lambda **kw: object())
    monkeypatch.setenv('SSL_CERT_FILE', '/synthetic/ca.crt')
    jobs = set(probe.APPS) | {'gateway-native', 'qdrant', 'mysqld', 'redis', 'otel-collector',
                              'prometheus', 'loki', 'tempo', 'alloy'}
    targets = [{'labels': {'job': job}, 'health': 'up'} for job in jobs]
    calls = []
    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        if '/api/health' in url:
            return '{"database":"ok"}'
        if '/api/v1/targets' in url:
            return json.dumps({'data': {'activeTargets': targets}})
        if '/api/v1/rules' in url:
            return '{"data":{"groups":[{"rules":[{"health":"ok"}]}]}}'
        if 'mysqld-exporter:' in url:
            return 'mysql_up 1\n'
        if '-exporter:' in url:
            return 'redis_up 1\n'
        return ''
    monkeypatch.setattr(probe, 'get', fake_get)
    assert probe.main() == 0
    assert len([row for row in calls if ':9108/' in row[0]]) == len(probe.APPS)
    assert all(row[1]['token'] == 'synthetic-metrics-token' for row in calls if ':9108/' in row[0])
    output = capsys.readouterr()
    assert 'scrapes/rules/qdrant: PASS' in output.out
    assert 'synthetic-metrics-token' not in output.out
    targets[0]['health'] = 'down'
    assert probe.main() == 1
    assert capsys.readouterr().err == 'probe: FAIL\n'


def test_internal_ca_path_falls_back_to_the_secrets_dir_when_the_render_omits_it(tmp_path, monkeypatch):
    """`docker compose config` omits top-level secrets no rendered service uses (internal_ca is init-only)."""

    import importlib.util
    import sys
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "observability_runtime_ca", Path(__file__).resolve().parents[3] / "tools/production/observability_runtime.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    env = tmp_path / ".env.production"
    env.write_text("RAG_API_PORT=8443\nRAG_SECRETS_DIR=/opt/rag-assistant/secrets\n")
    monkeypatch.setenv("RAG_ENV_FILE", str(env))
    runtime = object.__new__(module.Runtime)
    assert runtime.internal_ca_path({"services": {}}) == Path("/opt/rag-assistant/secrets/files/internal-ca.crt")
    assert runtime.internal_ca_path({"secrets": {"internal_ca": {"file": "/x/ca.crt"}}}) == Path("/x/ca.crt")
    env.write_text("RAG_SECRETS_DIR=relative\n")
    with __import__("pytest").raises(RuntimeError):
        runtime.internal_ca_path({})
