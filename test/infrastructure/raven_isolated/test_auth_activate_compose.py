"""Contracts owned by the isolated signed-auth activation compose overlay."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ACTIVATION = (ROOT / "infrastructure/raven_isolated/auth.activate.compose.yml").read_text(encoding="utf-8")


def test_activation_overlay_reuses_the_single_dedicated_replay_service() -> None:
    assert '\n  raven-service-auth-replay:\n' not in ACTIVATION
    assert 'redis://raven-service-auth-replay:6379/0' in ACTIVATION


def test_bridge_activation_has_a_least_privilege_initializer_for_library_keys() -> None:
    bridge = (ROOT / "infrastructure/raven_isolated/auth.bench.activate.compose.yml").read_text(encoding="utf-8")
    assert "raven-service-auth-bridge-keys-init:" in bridge
    assert "bridge-library.json" in bridge
    assert "raven-isolated-bridge-auth-keys:/workspace/service-auth:ro" in bridge


def test_bridge_activation_stages_the_admin_key_without_granting_it() -> None:
    """Staged, guarded, and revocable -- but not configured by this overlay.

    The bind source is guarded by a file test because Docker turns a missing
    bind source into a directory: a deployment that has not re-run the
    provisioner must still be able to activate signed auth.  The ``else``
    branch removes a stale key from the named volume rather than leaving it
    behind once the source is gone.
    """

    bridge = (ROOT / "infrastructure/raven_isolated/auth.bench.activate.compose.yml").read_text(encoding="utf-8")
    assert "./.service-auth/bridge-admin.json:/source/bridge-admin.json:ro" in bridge
    assert "if [ -f /source/bridge-admin.json ]; then" in bridge
    assert "chmod 0600 /keys/bridge-admin.json" in bridge
    assert "else rm -f /keys/bridge-admin.json; fi" in bridge
    # Staging is not granting: the overlay ships the opt-in off, and the five
    # required keyrings' loop is untouched.
    assert 'RAVEN_ISOLATED_ENABLE_IDENTITY_RETIREMENT: "0"' in bridge
    assert "./.service-auth/bridge-native-feedback.json:/source/bridge-native-feedback.json:ro" in bridge
    assert "for name in bridge-outbound bridge-library bridge-result bridge-read bridge-stream bridge-native-feedback; do" in bridge
