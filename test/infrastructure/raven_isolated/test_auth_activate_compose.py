"""Contracts owned by the isolated signed-auth activation compose overlay."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ACTIVATION = (ROOT / "infrastructure/raven_isolated/auth.activate.compose.yml").read_text(encoding="utf-8")


def test_activation_overlay_reuses_the_single_dedicated_replay_service() -> None:
    assert '\n  raven-service-auth-replay:\n' not in ACTIVATION
    assert 'redis://raven-service-auth-replay:6379/0' in ACTIVATION


