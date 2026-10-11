import hashlib

import pytest

from tools.check_isolated_rollout_preflight import EXPECTED_REVISION, validate_preflight


def _private(path, content="secret"):
    path.write_text(content)
    path.chmod(0o600)


def _root(tmp_path):
    (tmp_path / "scr/integrations").mkdir(parents=True)
    (tmp_path / "scr/stores/library").mkdir(parents=True)
    (tmp_path / "infrastructure/raven_isolated").mkdir(parents=True)
    (tmp_path / "tools").mkdir()
    span_columns = '"rag_library_pages_json", "rag_library_source_spans_json"'
    scope_column = '"rag_library_selection_scope_digest"'
    (tmp_path / "scr/integrations/raven_persistence.py").write_text(f"head = \"{EXPECTED_REVISION}\"\n{span_columns}\n{scope_column}")
    (tmp_path / "scr/stores/library/evaluation_entrypoint.py").write_text(f"head = \"{EXPECTED_REVISION}\"\n{span_columns}\n{scope_column}")
    (tmp_path / "infrastructure/raven_isolated/api.compose.yml").write_text('command: ["alembic", "upgrade", "head"]')
    (tmp_path / "tools/verify_chat_schema_postflight.py").write_text("EXPECTED_REVISION = _REQUIRED_NATIVE_SCHEMA_REVISION")
    return tmp_path


def _runtime_and_backup(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    for name in (".runtime.env", ".api.runtime.env", ".gateway.runtime.env", ".auth.runtime.env", ".library.runtime.env"):
        _private(runtime / name)
    backup = tmp_path / "backup.sql"
    _private(backup, "-- MariaDB dump\nsynthetic")
    _private(backup.with_name("backup.sql.sha256"), hashlib.sha256(backup.read_bytes()).hexdigest() + "  backup.sql\n")
    return runtime, backup


def test_preflight_requires_private_current_backup_and_source_contracts(tmp_path):
    root = _root(tmp_path / "root")
    runtime, backup = _runtime_and_backup(tmp_path)

    result = validate_preflight(runtime_dir=runtime, backup=backup, root=root)

    assert result["status"] == "preflight_passed"
    assert result["expected_revision"] == EXPECTED_REVISION


def test_preflight_rejects_backup_digest_mismatch_before_rollout(tmp_path):
    root = _root(tmp_path / "root")
    runtime, backup = _runtime_and_backup(tmp_path)
    _private(backup.with_name("backup.sql.sha256"), "0" * 64 + "  backup.sql\n")

    with pytest.raises(ValueError, match="digest does not match"):
        validate_preflight(runtime_dir=runtime, backup=backup, root=root)


def test_preflight_rejects_a_runtime_file_that_is_not_private(tmp_path):
    root = _root(tmp_path / "root")
    runtime, backup = _runtime_and_backup(tmp_path)
    (runtime / ".api.runtime.env").chmod(0o644)

    with pytest.raises(ValueError, match=".api.runtime.env"):
        validate_preflight(runtime_dir=runtime, backup=backup, root=root)
