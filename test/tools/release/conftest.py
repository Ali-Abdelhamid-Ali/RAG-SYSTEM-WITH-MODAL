"""Frozen source fixtures for uncommitted integration review; no real repo writes."""
import shutil
import subprocess

import pytest

from tools.release.export_app_repo import ROOT


@pytest.fixture
def snapshot_repo(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    for name in ("bridge", "contracts"):
        shutil.copytree(ROOT / name, repo / name, ignore=shutil.ignore_patterns("__pycache__", "build", "*.egg-info"))
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Offline Fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "synthetic snapshot"], check=True)
    return repo
