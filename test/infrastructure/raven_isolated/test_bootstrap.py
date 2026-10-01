"""Startup contracts owned by the isolated Bench bootstrap script."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BOOTSTRAP = (ROOT / "infrastructure/raven_isolated/bootstrap.sh").read_text(encoding="utf-8")


def test_signed_bench_lease_is_not_overwritten_by_legacy_default() -> None:
    assert 'raven_stream_auth_ttl_seconds=60' in BOOTSTRAP
    assert 'set-config raven_chat_stream_auth_ttl_seconds "$raven_stream_auth_ttl_seconds"' in BOOTSTRAP
    assert 'set-config raven_chat_stream_auth_ttl_seconds 120' not in BOOTSTRAP


def test_ready_marker_does_not_skip_bridge_lifecycle_validation() -> None:
    marker_end = BOOTSTRAP.index("# Keep the runnable bridge aligned")
    lifecycle = 'bench --site "$site" execute raven_chat_bridge.provisioning.after_migrate'
    assert lifecycle not in BOOTSTRAP[:marker_end]
    assert lifecycle in BOOTSTRAP[marker_end:]


def test_bridge_source_manifest_refreshes_the_message_edit_hook_without_staged_guard() -> None:
    """A ready marker must not leave the executable bridge hooks stale."""
    assert "raven_chat_bridge/hooks.py" in BOOTSTRAP
    assert 'install -D -m 0644 "$source_file" "$runtime_file"' in BOOTSTRAP
    assert 'if [ "$bridge_source_changed" -eq 1 ]; then' in BOOTSTRAP
    assert 'bench --site "$site" clear-cache' in BOOTSTRAP
    assert '--exclude="raven_chat_bridge/wsgi_s2s_guard.py"' in BOOTSTRAP
    manifest = BOOTSTRAP.split("bridge_python_files=(", 1)[1].split(")", 1)[0]
    assert "raven_chat_bridge/wsgi_s2s_guard.py" not in manifest
