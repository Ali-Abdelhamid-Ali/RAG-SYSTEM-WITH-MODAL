"""GPU revision records prevent rollback to an incompatible release."""
from pathlib import Path
import subprocess
import os

ROOT = Path(__file__).resolve().parents[3]


def test_rollback_refuses_until_previous_gpu_revision_is_restored(tmp_path: Path):
    root = tmp_path / 'root'
    state = root / 'ci/state'
    state.mkdir(parents=True)
    old, new = root / 'releases' / ('b' * 40), root / 'releases' / ('a' * 40)
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    (root / 'current').symlink_to(new)
    (state / 'previous-release').write_text(str(old))
    (state / 'live-gpu').write_text('a' * 40 + '\n')
    (state / 'previous-gpu').write_text('b' * 40 + '\n')
    (state / 'gpu-releases').mkdir()
    (state / 'gpu-releases' / ('b' * 40)).write_text('b' * 40 + '\n')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'flock').write_text('#!/bin/bash\nexit 0\n')
    (bin_dir / 'flock').chmod(0o755)
    script = tmp_path / 'rollback.sh'
    script.write_text((ROOT / 'infrastructure/ci/rollback.sh').read_text().replace('ROOT=/opt/rag-assistant', f'ROOT={root}'))
    result = subprocess.run(['bash', str(script)], env=dict(os.environ, PATH=f'{bin_dir}:/usr/bin:/bin'), capture_output=True, text=True)
    assert result.returncode != 0
    assert 'restore GPU revision' in result.stderr
    assert (state / 'rollback-required-gpu').read_text().strip() == 'b' * 40
    assert (root / 'current').resolve() == new


def test_unchanged_gpu_records_deployed_revision_without_docker(tmp_path: Path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    git = bin_dir / 'git'
    git.write_text('#!/bin/bash\ncase "$1" in rev-parse) printf "%s\\n" "' + 'a' * 40 + '";; cat-file|diff) exit 0;; *) exit 8;; esac\n')
    git.chmod(0o755)
    revision = tmp_path / 'gpu-revision'
    env = dict(os.environ, PATH=f'{bin_dir}:/usr/bin:/bin', GPU_REVISION_FILE=str(revision), GITHUB_SHA='a' * 40)
    result = subprocess.run(['bash', str(ROOT / 'infrastructure/ci/gpu_deploy.sh'), str(tmp_path), 'b' * 40], env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert revision.read_text().strip() == 'b' * 40


def test_gpu_transition_records_current_release_and_new_revision(tmp_path: Path):
    root = tmp_path / 'root'
    state = root / 'ci/state'
    state.mkdir(parents=True)
    current = root / 'releases' / ('a' * 40)
    current.mkdir(parents=True)
    (root / 'current').symlink_to(current)
    (state / 'live-gpu').write_text('b' * 40 + '\n')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'flock').write_text('#!/bin/bash\nexit 0\n')
    (bin_dir / 'flock').chmod(0o755)
    script = tmp_path / 'deploy.sh'
    script.write_text((ROOT / 'infrastructure/ci/deploy.sh').read_text().replace('ROOT=/opt/rag-assistant', f'ROOT={root}'))
    env = dict(os.environ, PATH=f'{bin_dir}:/usr/bin:/bin')
    subprocess.run(['bash', str(script), '--begin-gpu'], env=env, capture_output=True, text=True, check=True)
    assert (state / 'gpu-transition').exists()
    assert (state / 'gpu-releases' / ('a' * 40)).read_text().strip() == 'b' * 40
    subprocess.run(['bash', str(script), '--finish-gpu', 'c' * 40], env=env, capture_output=True, text=True, check=True)
    assert (state / 'live-gpu').read_text().strip() == 'c' * 40
    assert not (state / 'gpu-transition').exists()
