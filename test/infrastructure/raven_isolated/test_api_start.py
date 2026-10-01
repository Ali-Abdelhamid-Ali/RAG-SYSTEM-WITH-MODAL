"""Startup contracts owned by the isolated API launcher."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
API_START = (ROOT / "infrastructure/raven_isolated/api-start.sh").read_text(encoding="utf-8")


def test_auth_runtime_file_selects_signed_activation_overlay() -> None:
    assert '-f "$here/api.compose.yml" -f "$here/auth.activate.compose.yml" "$@"' in API_START
    assert 'auth.compose.yml' not in API_START
