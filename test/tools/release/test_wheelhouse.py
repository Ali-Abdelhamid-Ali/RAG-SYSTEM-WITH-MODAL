"""Offline release bundle checks: fake pip downloads, real hashing and filesystem."""
import hashlib
import subprocess
from pathlib import Path

import pytest

from tools.release import build_wheelhouse as tool


def fixture_lock(tmp_path, packages=None):
    packages = packages or {'demo': b'demo wheel', 'alpha': b'alpha wheel'}
    lock = tmp_path / 'requirements.txt'
    lock.write_text(''.join(f'{name}==1.0 --hash=sha256:{hashlib.sha256(data).hexdigest()}\n' for name, data in packages.items()))
    return lock, packages


def fake_pip(monkeypatch, packages, calls):
    def download(command, **kwargs):
        calls.append(command)
        destination = Path(command[command.index('--dest') + 1])
        for name, data in packages.items():
            (destination / f'{name}-1.0-py3-none-any.whl').write_bytes(data)
    monkeypatch.setattr(tool.subprocess, 'run', download)


def bundle(tmp_path, monkeypatch):
    lock, packages = fixture_lock(tmp_path)
    calls = []
    fake_pip(monkeypatch, packages, calls)
    output = tmp_path / 'wheelhouse'
    tool.build(lock, output)
    return lock, output, calls


def test_download_target_hashes_and_deterministic_manifest(tmp_path, monkeypatch):
    lock, output, calls = bundle(tmp_path, monkeypatch)
    command = calls[0]
    assert command[1:5] == ['-m', 'pip', '--isolated', 'download']
    assert '--only-binary=:all:' in command and '--require-hashes' in command
    assert command[command.index('--implementation') + 1] == 'cp'
    assert command[command.index('--python-version') + 1] == '312'
    assert command[command.index('--abi') + 1] == 'cp312'
    assert [command[i + 1] for i, value in enumerate(command) if value == '--platform'] == ['manylinux2014_x86_64', 'manylinux_2_17_x86_64']
    assert tool.CPU_INDEX in command
    lines = (output / tool.MANIFEST).read_text().splitlines()
    assert [line.split('  ')[1] for line in lines] == ['alpha-1.0-py3-none-any.whl', 'demo-1.0-py3-none-any.whl']
    tool.verify(lock, output)
    assert len(calls) == 1  # verification never invokes pip
    assert not (output / tool.OBSERVED).exists()
    with pytest.raises(ValueError, match='already exists'):
        tool.build(lock, output)


@pytest.mark.parametrize('mutation', ['bytes', 'manifest', 'missing-manifest', 'extra', 'missing-wheel', 'symlink', 'traversal', 'directory', 'wrong-version', 'wrong-platform', 'wrong-python'])
def test_verify_refuses_tampering(tmp_path, monkeypatch, mutation):
    lock, output, _ = bundle(tmp_path, monkeypatch)
    wheel = output / 'demo-1.0-py3-none-any.whl'
    if mutation == 'bytes':
        wheel.write_bytes(b'tampered')
    elif mutation == 'manifest':
        (output / tool.MANIFEST).write_text('0' * 64 + '  demo-1.0-py3-none-any.whl\n')
    elif mutation == 'missing-manifest':
        (output / tool.MANIFEST).unlink()
    elif mutation == 'extra':
        (output / 'extra-1.0-py3-none-any.whl').write_bytes(b'extra')
    elif mutation == 'missing-wheel':
        wheel.unlink()
    elif mutation == 'symlink':
        wheel.unlink()
        wheel.symlink_to(lock)
    elif mutation == 'traversal':
        (output / tool.MANIFEST).write_text('0' * 64 + '  ../../outside\n')
    elif mutation == 'directory':
        (output / 'nested').mkdir()
    else:
        name = {'wrong-version': 'demo-2.0-py3-none-any.whl', 'wrong-platform': 'demo-1.0-cp312-cp312-win_amd64.whl',
                'wrong-python': 'demo-1.0-cp313-cp313-manylinux2014_x86_64.whl'}[mutation]
        wheel.rename(output / name)
    with pytest.raises(ValueError):
        tool.verify(lock, output)


@pytest.mark.parametrize('entry', ['demo==1.0', 'demo>=1.0', '-r other.txt', 'demo @ https://invalid/wheel.whl', 'demo==1.0 --hash=md5:abc', 'demo==1.0; python_version>"3"', ''])
def test_invalid_or_unhashed_lock_refused_before_pip(tmp_path, monkeypatch, entry):
    lock = tmp_path / 'lock.txt'
    lock.write_text(entry)
    calls = []
    fake_pip(monkeypatch, {}, calls)
    with pytest.raises(ValueError):
        tool.build(lock, tmp_path / 'out')
    assert calls == []


@pytest.mark.parametrize('failure', ['hash', 'missing', 'pip'])
def test_failed_download_never_publishes_manifest(tmp_path, monkeypatch, failure):
    lock, _ = fixture_lock(tmp_path, {'demo': b'expected'})
    calls = []
    fake_pip(monkeypatch, {'demo': b'wrong'} if failure == 'hash' else {}, calls)
    if failure == 'pip':
        def fail(*args, **kwargs):
            raise subprocess.CalledProcessError(1, 'pip')
        monkeypatch.setattr(tool.subprocess, 'run', fail)
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        tool.build(lock, tmp_path / 'out')
    assert not (tmp_path / 'out').exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == ['requirements.txt']


def test_unhashed_bootstrap_warns_and_records_observed_hashes(tmp_path, monkeypatch, capsys):
    lock, packages = fixture_lock(tmp_path)
    lock.write_text('demo==1.0\nalpha==1.0\n')
    calls = []
    fake_pip(monkeypatch, packages, calls)
    output = tmp_path / 'out'
    args = ['--lock', str(lock), '--wheelhouse', str(output)]
    assert tool.main(args + ['--allow-unhashed']) == 0
    assert 'WARNING' in capsys.readouterr().err
    assert '--require-hashes' not in calls[0]
    assert (output / tool.OBSERVED).read_bytes() == (output / tool.MANIFEST).read_bytes()
    assert tool.main(args + ['--verify-only']) == 1
    assert tool.main(args + ['--verify-only', '--allow-unhashed']) == 0
    (output / tool.OBSERVED).unlink()
    assert tool.main(args + ['--verify-only', '--allow-unhashed']) == 1


def test_partial_hash_lock_still_enforces_existing_hash(tmp_path, monkeypatch):
    lock, _ = fixture_lock(tmp_path, {'demo': b'expected'})
    lock.write_text(lock.read_text() + 'alpha==1.0\n')
    fake_pip(monkeypatch, {'demo': b'tampered', 'alpha': b'alpha'}, [])
    with pytest.raises(ValueError, match='does not match lock'):
        tool.build(lock, tmp_path / 'out', allow_unhashed=True)


def test_multiline_and_multiple_hashes(tmp_path):
    lock = tmp_path / 'lock.txt'
    lock.write_text('# compiled lock\nDemo_pkg==1.0 \\\n --hash=sha256:' + 'a' * 64 + ' \\\n --hash=sha256:' + 'b' * 64 + '\n')
    assert tool.read_lock(lock) == {'demo-pkg': ('1.0', {'a' * 64, 'b' * 64})}


def test_docker_verifies_before_offline_install():
    docker = Path('infrastructure/retrieval/Dockerfile').read_text()
    assert docker.index('build_wheelhouse.py --lock') < docker.index('pip install --no-index')
    assert '--verify-only' in docker and '--require-hashes' in docker and '--allow-unhashed' not in docker
