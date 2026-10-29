"""Startup contracts owned by the isolated Bench bootstrap script."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BOOTSTRAP = (ROOT / "infrastructure/raven_isolated/bootstrap.sh").read_text(encoding="utf-8")


def test_native_raven_upload_admission_matches_the_50_mib_library_ceiling() -> None:
    assert '"fieldname":"max_file_size","value":50' in BOOTSTRAP


def test_gpu_free_bootstrap_preserves_normal_procfile_and_never_resolves_online_packages():
    assert 'RAVEN_ISOLATED_OFFLINE_ACCEPTANCE' in BOOTSTRAP
    assert 'export PIP_NO_INDEX=1' in BOOTSTRAP
    assert 'yarn install --offline --frozen-lockfile' in BOOTSTRAP
    assert "awk '!/^(schedule|.*worker):/' Procfile" in BOOTSTRAP
    assert 'exec bench start --procfile "$offline_procfile"' in BOOTSTRAP
    assert 'refresh_raven_patch_tree.sh' not in BOOTSTRAP  # unpatched Raven since 2026-10-29
    assert '.isolated-raven-asset-fingerprint' in BOOTSTRAP


