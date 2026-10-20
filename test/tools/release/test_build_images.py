"""Image builder integration uses a real Git snapshot and a fake Docker CLI."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.release import build_images as builder
from tools.release.export_app_repo import canonical, digest

from .test_manifest import image_archive


@pytest.mark.parametrize(('retrieval', 'wheel_state'), [(False, 'valid'), (True, 'valid'), (True, 'tampered'), (True, 'missing')])
def test_build_binds_frozen_context_and_tests_the_same_oci_config(tmp_path, monkeypatch, retrieval, wheel_state):
    repo = tmp_path / 'repo'
    repo.mkdir()
    for role, name in builder.DOCKERFILES.items():
        if role == 'retrieval' and not retrieval:
            continue
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('FROM scratch\n')
    lock = repo / 'infrastructure/retrieval/requirements-lock.txt'
    lock.parent.mkdir(parents=True, exist_ok=True)
    wheel_bytes = b'locked fixture wheel'
    wheel_hash = hashlib.sha256(wheel_bytes).hexdigest()
    lock.write_text(f'demo==1.0 --hash=sha256:{wheel_hash}\n')
    for args in (['init', '-q'], ['add', '.'], ['-c', 'user.name=test', '-c', 'user.email=test@invalid', '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture']):
        subprocess.run(['git', '-C', str(repo), *args], check=True)
    commit = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    wheelhouse = repo / 'infrastructure/retrieval/wheelhouse'
    wheelhouse.mkdir()
    (wheelhouse / 'demo-1.0-py3-none-any.whl').write_bytes(wheel_bytes)
    (wheelhouse / 'MANIFEST.sha256').write_text(f'{wheel_hash}  demo-1.0-py3-none-any.whl\n')
    # A changed working-tree lock must never authorize artifacts for the commit.
    lock.write_text('uncommitted==9.9\n')
    (repo / 'uncommitted-canary').write_text('must not enter image context')
    out = tmp_path / 'out'
    base = 'python:3.12-slim@sha256:' + 'a' * 64
    scanner = 'docker/buildkit-syft-scanner@sha256:' + 'b' * 64
    monkeypatch.setattr(sys, 'argv', ['build-images', '--repo', str(repo), '--commit', commit,
                                     '--out', str(out), '--python-base', base, '--sbom-generator', scanner])
    real_run, real_output = subprocess.run, subprocess.check_output
    calls = []
    config_digest = 'sha256:' + digest(canonical({'os': 'linux', 'architecture': 'amd64', 'config': {'Labels': {'org.opencontainers.image.revision': commit}}}))

    def run(*command, **kwargs):
        if command[0] == 'git':
            return real_run(command, check=True, **kwargs)
        calls.append(command)
        if command[:3] == ('docker', 'buildx', 'build'):
            context = Path(command[-1])
            assert not (context / 'uncommitted-canary').exists()
            staged = context / 'infrastructure/retrieval/wheelhouse'
            assert (staged / 'demo-1.0-py3-none-any.whl').read_bytes() == wheel_bytes
            assert (context / 'infrastructure/retrieval/requirements-lock.txt').read_text().startswith('demo==1.0 --hash=')
            assert f'org.opencontainers.image.revision={commit}' in command
            if str(builder.DOCKERFILES['generation']) in command[command.index('--file') + 1]:
                assert command[command.index('--tag') + 1] == f'rag-assistant-generation:a0-{commit[:7]}'
                assert '--build-arg' not in command
            else:
                assert base in command[command.index('--build-arg') + 1]
            if '--output' in command:
                destination = Path(command[command.index('--output') + 1].split('dest=')[1])
                sha = image_archive(destination, commit)
                Path(command[command.index('--metadata-file') + 1]).write_text(json.dumps({'containerimage.digest': sha}))
                assert f'type=sbom,generator={scanner}' in command
            else:
                assert '--load' in command and '--sbom=false' in command

    def output(command, **kwargs):
        if command[0] == 'git':
            return real_output(command, **kwargs)
        calls.append(tuple(command))
        if command[:3] == ['docker', 'image', 'inspect']:
            return config_digest + '\n'
        assert command[-1] == 'heads'
        return '20261019_head (head)\n'

    monkeypatch.setattr(builder, 'run', run)
    monkeypatch.setattr(builder.subprocess, 'check_output', output)
    if not retrieval:
        with pytest.raises(ValueError, match="required A0 image Dockerfile missing"):
            builder.main()
        assert calls == []
        return
    if wheel_state != 'valid':
        wheel = wheelhouse / 'demo-1.0-py3-none-any.whl'
        if wheel_state == 'tampered':
            wheel.write_bytes(b'tampered')
        else:
            wheel.unlink()
        with pytest.raises(ValueError):
            builder.main()
        assert calls == []
        return
    builder.main()
    record = json.loads((out / 'images.json').read_text())
    roles = {'api', 'gateway', 'generation'} | ({'retrieval'} if retrieval else set())
    assert record['source_commit'] == commit
    assert {i['role'] for i in record['images']} == roles
    assert len([c for c in calls if c[:3] == ('docker', 'buildx', 'build')]) == 2 * len(roles)
    assert (out / 'alembic-head.txt').read_text() == '20261019_head\n'
    assert not any(c[:2] in {('docker', 'push'), ('docker', 'login')} for c in calls)
    smoke = next(c for c in calls if 'generation_import_smoke_ok' in c[-1])
    assert '--network' in smoke and smoke[smoke.index('--network') + 1] == 'none'
    assert '--read-only' in smoke


def test_generation_only_build_needs_no_retrieval_wheels_or_python_base(tmp_path, monkeypatch):
    repo = tmp_path / 'repo'
    dockerfile = repo / builder.DOCKERFILES['generation']
    dockerfile.parent.mkdir(parents=True)
    dockerfile.write_text('FROM scratch\n')
    policy = repo / 'infrastructure/modal/manifest.toml'
    policy.parent.mkdir(parents=True)
    policy.write_text('# fixture\n')
    for args in (['init', '-q'], ['add', '.'], ['-c', 'user.name=test', '-c', 'user.email=test@invalid',
                 '-c', 'commit.gpgsign=false', 'commit', '-qm', 'fixture']):
        subprocess.run(['git', '-C', str(repo), *args], check=True)
    commit = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    out = tmp_path / 'out'
    monkeypatch.setattr(sys, 'argv', ['build-images', '--repo', str(repo), '--commit', commit, '--out', str(out),
                                     '--role', 'generation', '--sbom-generator', 'tool/scanner@sha256:' + 'b' * 64])
    real_run, real_output = subprocess.run, subprocess.check_output
    config_digest = 'sha256:' + digest(canonical({'os': 'linux', 'architecture': 'amd64',
                                                'config': {'Labels': {'org.opencontainers.image.revision': commit}}}))
    calls = []
    def run(*command, **kwargs):
        if command[0] == 'git':
            return real_run(command, check=True, **kwargs)
        calls.append(command)
        if command[:3] == ('docker', 'buildx', 'build') and '--output' in command:
            archive = Path(command[command.index('--output') + 1].split('dest=')[1])
            sha = image_archive(archive, commit)
            Path(command[command.index('--metadata-file') + 1]).write_text(json.dumps({'containerimage.digest': sha}))
    def output(command, **kwargs):
        return real_output(command, **kwargs) if command[0] == 'git' else config_digest + '\n'
    monkeypatch.setattr(builder, 'run', run)
    monkeypatch.setattr(builder.subprocess, 'check_output', output)
    monkeypatch.setattr(builder, 'verify_wheelhouse', lambda *a: pytest.fail('generation must not stage retrieval wheels'))
    builder.main()
    record = json.loads((out / 'images.json').read_text())
    assert [item['role'] for item in record['images']] == ['generation']
    assert record['images'][0]['local_tag'] == f'rag-assistant-generation:a0-{commit[:7]}'
    assert all('--build-arg' not in command for command in calls)
