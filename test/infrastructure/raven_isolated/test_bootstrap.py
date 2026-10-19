"""Startup contracts owned by the isolated Bench bootstrap script."""

from __future__ import annotations

import shlex
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BOOTSTRAP = (ROOT / "infrastructure/raven_isolated/bootstrap.sh").read_text(encoding="utf-8")


def test_signed_bench_lease_is_not_overwritten_by_legacy_default() -> None:
    assert 'raven_stream_auth_ttl_seconds=60' in BOOTSTRAP
    assert 'set-config raven_chat_stream_auth_ttl_seconds "$raven_stream_auth_ttl_seconds"' in BOOTSTRAP
    assert 'set-config raven_chat_stream_auth_ttl_seconds 120' not in BOOTSTRAP


def test_ready_marker_does_not_skip_bridge_lifecycle_validation() -> None:
    marker_end = BOOTSTRAP.index("# Keep the runnable bridge aligned")
    lifecycle = 'bench --site "$site" execute raven_chat_bridge.provisioning.provision_lifecycle_schema'
    assert lifecycle not in BOOTSTRAP[:marker_end]
    assert lifecycle in BOOTSTRAP[marker_end:]


def test_bootstrap_runs_only_the_strict_lifecycle_and_then_re_enables_the_bridge() -> None:
    """``after_migrate`` would switch the bridge off on a schema error and stay green.

    The enable switch is otherwise written only on the first start (inside the
    ready-marker block), so a restart after a repaired schema must write it
    again, and drop the switch-off reason, right after the strict check.
    """

    assert "provisioning.after_migrate" not in BOOTSTRAP
    strict = 'bench --site "$site" execute raven_chat_bridge.provisioning.provision_lifecycle_schema\n'
    tail = BOOTSTRAP.split(strict, 1)[1]
    assert tail.startswith(
        '  bench --site "$site" set-config raven_chat_bridge_enabled 1\n'
        '  bench --site "$site" set-config raven_chat_bridge_disabled_reason None\n'
        "fi\n"
    )
    marker_end = BOOTSTRAP.index("# Keep the runnable bridge aligned")
    assert BOOTSTRAP.index(strict) > marker_end


def test_bridge_source_manifest_refreshes_the_message_edit_hook_without_staged_guard() -> None:
    """A ready marker must not leave the executable bridge hooks stale."""
    assert "raven_chat_bridge/hooks.py" in BOOTSTRAP
    assert 'install -D -m 0644 "$source_file" "$runtime_file"' in BOOTSTRAP
    assert 'if [ "$bridge_source_changed" -eq 1 ]; then' in BOOTSTRAP
    assert 'bench --site "$site" clear-cache' in BOOTSTRAP
    assert '--exclude="raven_chat_bridge/wsgi_s2s_guard.py"' in BOOTSTRAP
    manifest = BOOTSTRAP.split("bridge_python_files=(", 1)[1].split(")", 1)[0]
    assert "raven_chat_bridge/wsgi_s2s_guard.py" not in manifest


def test_signed_bench_includes_the_separate_library_keyring_and_library_bridge_modules() -> None:
    assert "bridge-library" in BOOTSTRAP
    assert "raven_service_auth_library_keyring_file" in BOOTSTRAP
    manifest = BOOTSTRAP.split("bridge_python_files=(", 1)[1].split(")", 1)[0]
    assert "raven_chat_bridge/library_actions.py" in manifest
    assert "raven_chat_bridge/library_fixture.py" in manifest
    assert "raven_chat_bridge/library_selection.py" in manifest
    assert "raven_chat_bridge/library_selection.py" in manifest


def test_the_identity_retirement_audit_path_is_a_separate_deliberate_opt_in() -> None:
    """A deletion path must not be reachable by configuring signed auth alone.

    Two site_config keys have to be written for the audit path to be live, and
    this block is the only place that writes either.  The strict-boolean flag
    is written with ``--parse``, which is what produces a real JSON ``true``;
    a plain ``set-config`` would store the string ``"True"``, and the bridge
    compares with ``is True``, so the hook would stay off while looking on.
    """

    assert 'if [ "${RAVEN_ISOLATED_ENABLE_IDENTITY_RETIREMENT:-0}" = "1" ]; then' in BOOTSTRAP
    enabled = BOOTSTRAP.split('if [ "${RAVEN_ISOLATED_ENABLE_IDENTITY_RETIREMENT:-0}" = "1" ]; then', 1)[1]
    opted_in, revoked = enabled.split("\n  else\n", 1)
    revoked = revoked.split("\n  fi\n", 1)[0]

    # Opted in: the narrow keyring is installed owner-only, its path is
    # configured, and the strict boolean becomes a real JSON true.
    assert 'install -m 0600 "/workspace/service-auth/bridge-admin.json"' in opted_in
    assert "set-config raven_service_auth_admin_keyring_file \"$bridge_auth_dir/bridge-admin.json\"" in opted_in
    assert "set-config --parse raven_chat_bridge_identity_retirement_enabled True" in opted_in
    # And it fails closed rather than enabling a hook that cannot sign.
    assert 'if [ ! -r "/workspace/service-auth/bridge-admin.json" ]; then' in opted_in
    assert "exit 77" in opted_in

    # Not opted in: both are written explicitly.  site_config.json survives a
    # restart, so a previous opt-in has to be revoked, not merely not renewed.
    assert "set-config --parse raven_chat_bridge_identity_retirement_enabled False" in revoked
    assert 'set-config raven_service_auth_admin_keyring_file ""' in revoked
    # The empty path is cleared BEFORE the file is removed: the other order
    # would leave verify_runtime_configuration loading a path that is gone,
    # which fails bootstrap instead of disabling one optional purpose.
    assert revoked.index('raven_service_auth_admin_keyring_file ""') < revoked.index(
        'rm -f "$bridge_auth_dir/bridge-admin.json"'
    )

    # The ADMIN key is never added to the loop that installs the five required
    # keyrings, so signed auth alone never puts it on the bench.
    required = BOOTSTRAP.split("for keyring in ", 1)[1].split("; do", 1)[0]
    assert "bridge-admin" not in required


def test_managed_patch_chain_includes_durable_library_citation_rendering() -> None:
    apply_script = (ROOT / "infrastructure/raven_frontend/apply_raven_bridge_patch.sh").read_text(encoding="utf-8")
    assert "0004-raven-bridge-library-citations.patch" in apply_script
    assert '"$library_citations_patch"' in apply_script
    assert "0006-raven-bridge-library-relevance.patch" in apply_script
    assert '"$library_relevance_patch"' in apply_script


def test_relevance_patch_keeps_scores_label_only_and_has_safe_vitest_coverage() -> None:
    patch = (ROOT / "infrastructure/raven_frontend/patches/0006-raven-bridge-library-relevance.patch").read_text(encoding="utf-8")
    assert "library_relevance_for_reply" in patch
    assert '"reranker_relevance_transform"' in patch
    assert "Raw score" in patch and "confidence" in patch
    assert "safely hides empty, unknown, partial, and inconsistent scores" in patch


def test_native_raven_upload_admission_matches_the_50_mib_library_ceiling() -> None:
    assert '"fieldname":"max_file_size","value":50' in BOOTSTRAP


def test_library_selection_patch_mounts_the_bridge_gated_panel_in_direct_messages() -> None:
    """The first-question picker must reach a parent DM, not only AI threads."""
    selection_patch = (ROOT / "infrastructure/raven_frontend/patches/0003-raven-bridge-library-selection.patch").read_text(encoding="utf-8")
    assert "apps/web/src/components/features/dm-channel/DMChannelHeader.tsx" in selection_patch
    assert 'import { RagChatThreadPanel } from "@components/features/rag-chat/RagChatThreadPanel"' in selection_patch
    assert '<RagChatThreadPanel key={channelID} channelID={channelID} />' in selection_patch


def test_library_selection_patch_exposes_the_same_study_action_in_default_grid_view() -> None:
    """Students should not need to switch away from Raven's default grid view."""
    selection_patch = (ROOT / "infrastructure/raven_frontend/patches/0003-raven-bridge-library-selection.patch").read_text(encoding="utf-8")
    assert "canStageStudySource={assistantManaged && isStudySourceCandidate(file)" in selection_patch
    assert "const FileGridTile = memo(({ file, member, index, onOpen, onStageStudySource, staging, canStageStudySource }" in selection_patch
    assert 'aria-label={_("Add {0} to study sources", [file.title])}' in selection_patch


def test_gpu_free_bootstrap_preserves_normal_procfile_and_never_resolves_online_packages():
    assert 'RAVEN_ISOLATED_OFFLINE_ACCEPTANCE' in BOOTSTRAP
    assert 'export PIP_NO_INDEX=1' in BOOTSTRAP
    assert 'yarn install --offline --frozen-lockfile' in BOOTSTRAP
    assert "awk '!/^(schedule|.*worker|raven_stream_relay):/' Procfile" in BOOTSTRAP
    assert 'exec bench start --procfile "$offline_procfile"' in BOOTSTRAP
    assert 'refresh_raven_patch_tree.sh' in BOOTSTRAP
    assert '.isolated-raven-asset-fingerprint' in BOOTSTRAP


def test_offline_wheel_guard_rejects_stale_package_before_install(tmp_path):
    """Execute the actual bootstrap guard against current and stale wheel bytes."""
    import subprocess
    import sys
    import zipfile
    source = tmp_path / "source"
    source.mkdir()
    (source / "__init__.py").write_text("VERSION = 1\n")
    # Local packaging artifacts are not package source and must not be compared.
    generated = source / "build/lib/raven_service_auth"
    generated.mkdir(parents=True)
    (generated / "__init__.py").write_text("old build artifact")
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    wheel = wheels / "raven_service_auth-0.1.0-py3-none-any.whl"
    guard = BOOTSTRAP.split("<<'PY_WHEEL'\n", 1)[1].split("\nPY_WHEEL", 1)[0]
    guard = guard.replace('"/workspace/offline-auth-wheels"', repr(str(wheels)))
    with zipfile.ZipFile(wheel, "w") as package:
        package.writestr("raven_service_auth/__init__.py", "VERSION = 1\n")
    result = subprocess.run([sys.executable, "-c", guard, str(source)], capture_output=True, text=True)
    assert result.returncode == 0 and str(wheel) in result.stdout
    (source / "__init__.py").write_text("VERSION = 2\n")
    stale = subprocess.run([sys.executable, "-c", guard, str(source)], capture_output=True, text=True)
    assert stale.returncode != 0 and "does not match" in stale.stderr


def test_service_auth_source_copy_excludes_regenerated_packaging_artifacts(tmp_path):
    """Execute the bootstrap's own copy pipeline: artifacts must not reach the build dir.

    The offline wheel guard above only compares top-level ``*.py``, so a stale
    module left inside a regenerated ``build/lib`` is invisible to it. Setuptools
    reuses that build directory without pruning, so the copy itself must drop it.
    """
    import shutil
    import subprocess
    copy_pipeline = BOOTSTRAP.split("# Copy package source only.", 1)[1]
    copy_pipeline = copy_pipeline.split('-xf -', 1)[0] + "-xf -"
    copy_pipeline = copy_pipeline.split("tar --exclude", 1)[1]
    copy_pipeline = "tar --exclude" + copy_pipeline
    assert copy_pipeline.count("tar ") == 2

    source = tmp_path / "source with space's"
    (source / "build/lib/raven_service_auth").mkdir(parents=True)
    (source / "raven_service_auth.egg-info").mkdir(parents=True)
    (source / "__pycache__").mkdir(parents=True)
    (source / "service_auth.py").write_text("CANONICAL = True\n")
    (source / "__init__.py").write_text("")
    (source / "pyproject.toml").write_text("[project]\nname = 'raven-service-auth'\n")
    (source / "build/lib/raven_service_auth/removed_module.py").write_text("STALE = True\n")
    (source / "raven_service_auth.egg-info/PKG-INFO").write_text("Name: raven-service-auth\n")
    (source / "__pycache__/service_auth.cpython-312.pyc").write_bytes(b"\x00")
    (source / "service_auth.pyc").write_bytes(b"\x00")
    dest = tmp_path / "destination with space's"
    dest.mkdir()

    script = copy_pipeline.replace("/workspace/raven-service-auth", shlex.quote(str(source)))
    script = script.replace('"$auth_package_dir"', shlex.quote(str(dest)))
    result = subprocess.run(
        ["bash", "-c", "set -Eeuo pipefail\n" + script],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    arrived = {p.relative_to(dest).as_posix() for p in dest.rglob("*")}
    assert arrived == {"service_auth.py", "__init__.py", "pyproject.toml"}
    assert (dest / "service_auth.py").read_text() == "CANONICAL = True\n"

    # The same pipeline must fail the bootstrap when the mounted source is gone,
    # rather than silently installing an empty package under `pipefail`.
    shutil.rmtree(source)
    missing = subprocess.run(
        ["bash", "-c", "set -Eeuo pipefail\n" + script],
        capture_output=True,
        text=True,
    )
    assert missing.returncode != 0


def test_bridge_source_manifest_is_every_bridge_python_file_but_the_staged_guard() -> None:
    """The restart refresh copies only the listed files into the bench volume.

    A bridge module missing from the list stays absent (or stale) on the bench
    while hooks.py and its importers already name it, so the bench processes
    fail with ImportError after a restart (lms_read, lms_sync_notify,
    identity_retirement and lms_fixture were missing until 2026-10-12).  Set
    equality, so a new module or a stale entry both fail here.
    """

    bridge_root = ROOT / "infrastructure/frappe_raven_chat_bridge"
    package = sorted(
        path.relative_to(bridge_root).as_posix()
        for path in (bridge_root / "raven_chat_bridge").rglob("*.py")
        if "__pycache__" not in path.parts
    )
    assert "raven_chat_bridge/lms_read.py" in package  # anti-vacuity
    manifest_block = BOOTSTRAP.split("bridge_python_files=(", 1)[1].split(")", 1)[0]
    manifest = [line.strip() for line in manifest_block.splitlines() if line.strip()]
    assert len(manifest) == len(set(manifest))
    # The only documented exclusion: the staged WSGI body guard (see the
    # comment above the manifest and the initial archive's --exclude).
    excluded = {"raven_chat_bridge/wsgi_s2s_guard.py"}
    assert set(manifest) == (set(package) - excluded) | {"setup.py"}
    for name in manifest:
        assert (bridge_root / name).is_file(), name
