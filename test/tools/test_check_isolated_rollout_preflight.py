import ast
import hashlib
from pathlib import Path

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
    cited_column = '"cited"'
    (tmp_path / "scr/schema_revision.py").write_text(
        f'CURRENT_SCHEMA_REVISION: str = "{EXPECTED_REVISION}"\n'
    )
    revision_import = "from scr.schema_revision import CURRENT_SCHEMA_REVISION\n"
    (tmp_path / "scr/integrations/raven_persistence.py").write_text(
        revision_import + f"_REQUIRED_NATIVE_SCHEMA_REVISION = CURRENT_SCHEMA_REVISION\n{span_columns}\n{scope_column}\n{cited_column}"
    )
    (tmp_path / "scr/stores/library/evaluation_entrypoint.py").write_text(
        revision_import + f"_EVALUATION_SCHEMA_HEAD = CURRENT_SCHEMA_REVISION\n{span_columns}\n{scope_column}\n{cited_column}"
    )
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
    assert result["required_citation_columns"] == ["cited"]


@pytest.mark.parametrize("source", [
    "scr/integrations/raven_persistence.py",
    "scr/stores/library/evaluation_entrypoint.py",
])
def test_preflight_rejects_a_runtime_that_no_longer_requires_the_cited_column(tmp_path, source):
    """Same head, ``"cited"`` dropped from one readiness contract: the preflight must refuse."""
    root = _root(tmp_path / "root")
    runtime, backup = _runtime_and_backup(tmp_path)
    path = root / source
    path.write_text(path.read_text().replace('\n"cited"', ""))
    assert '"cited"' not in path.read_text()

    with pytest.raises(ValueError, match="cited column"):
        validate_preflight(runtime_dir=runtime, backup=backup, root=root)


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


_REPO_ROOT = Path(__file__).resolve().parents[2]


def _alembic_heads() -> set[str]:
    def assignment(path: Path, name: str):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for item in tree.body:
            if isinstance(item, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == name for target in item.targets
            ):
                return ast.literal_eval(item.value)
        raise AssertionError(f"{name} missing from {path.name}")

    revisions = {
        assignment(path, "revision"): assignment(path, "down_revision")
        for path in (_REPO_ROOT / "alembic" / "versions").glob("*.py")
    }
    return set(revisions) - {down for down in revisions.values() if down is not None}


def test_expected_revision_is_the_single_alembic_head_and_the_runtime_requirement():
    """The fixtures above write ``EXPECTED_REVISION`` into their own files, so they
    pass whatever it says.  This pins it to the repository's real head and to the
    two readiness constants the preflight reads."""
    import importlib

    persistence = importlib.import_module("scr.integrations.raven_persistence")
    evaluation = importlib.import_module("scr.stores.library.evaluation_entrypoint")

    assert _alembic_heads() == {EXPECTED_REVISION}
    assert getattr(persistence, "_REQUIRED_NATIVE_SCHEMA_REVISION") == EXPECTED_REVISION
    assert getattr(evaluation, "_EVALUATION_SCHEMA_HEAD") == EXPECTED_REVISION


def test_preflight_source_contracts_pass_on_the_repository_itself(tmp_path):
    """The source checks run against the real files, not fixtures built from the constant."""
    runtime, backup = _runtime_and_backup(tmp_path)

    result = validate_preflight(runtime_dir=runtime, backup=backup, root=_REPO_ROOT)

    assert result["status"] == "preflight_passed"
    assert result["expected_revision"] == EXPECTED_REVISION


def test_preflight_direct_invocation_does_not_depend_on_pythonpath(tmp_path):
    import os
    import subprocess
    import sys

    result = subprocess.run(
        [sys.executable, "-I", "-S", str(_REPO_ROOT / "tools/check_isolated_rollout_preflight.py"), "--help"],
        cwd=tmp_path, env={key: value for key, value in os.environ.items() if key != "PYTHONPATH"},
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert "--backup" in result.stdout
