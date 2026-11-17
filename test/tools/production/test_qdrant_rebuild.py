"""Pin tools/production/qdrant_rebuild.sh (release 2026-11-08, D2; RUNBOOK.md §5.5).

No Docker: a stub ``docker`` on PATH plays the Compose project.  It keeps the
Qdrant collections and their point counts in a JSON state file, answers the
HTTP requests the script makes inside the qdrant container, and models
``qdrant-init`` as creating the two hybrid collections empty.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "tools" / "production" / "qdrant_rebuild.sh"
_LIB = _ROOT / "tools" / "production" / "backup-lib.sh"
_RUNBOOK = (_ROOT / "infrastructure" / "production" / "RUNBOOK.md").read_text(encoding="utf-8")
_COMPOSE = yaml.safe_load((_ROOT / "infrastructure" / "production" / "compose.yml").read_text(encoding="utf-8"))
_BASH = shutil.which("bash") or "/bin/bash"
_HYBRID = ("university_materials_hybrid_v1", "student_materials_hybrid_v1")
_DENSE = ("university_materials", "student_materials")
_COUNTS = {"university_materials_hybrid_v1": 1200, "student_materials_hybrid_v1": 7,
           "university_materials": 0, "student_materials": 0}

_STUB = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
state_path = os.environ["STUB_STATE"]
state = json.load(open(state_path))
log = open(os.environ["STUB_LOG"], "a", encoding="utf-8")
def save():
    json.dump(state, open(state_path, "w"))
def http(status, body):
    sys.stdout.write("HTTP/1.0 %d X\r\nContent-Type: application/json\r\n\r\n%s" % (status, json.dumps(body)))
if args[0] != "compose":
    log.write("unexpected %r\n" % args); sys.exit(9)
rest = args[args.index("-f") + 2:]
profile = rest[:2] == ["--profile", "retirement"]
if profile:
    rest = rest[2:]
if rest[:1] == ["ps"]:
    running = os.environ.get("STUB_RUNNING", "").split()
    sys.stdout.write("\n".join(s for s in running if profile or s != "retirement") + "\n"); sys.exit(0)
if rest == ["--profile", "init", "run", "--rm", "qdrant-init"]:
    log.write("qdrant-init\n")
    for name in ("university_materials_hybrid_v1", "student_materials_hybrid_v1"):
        state["collections"].setdefault(name, 0)
    save(); sys.exit(0)
if rest[:2] == ["exec", "-T"] and rest[2] == "qdrant" and rest[6:7] == ["qdrant-http"]:
    method, path = rest[7], rest[8]
    log.write("qdrant %s %s\n" % (method, path))
    name = path.split("/")[2] if path.count("/") >= 2 else ""
    if method == "GET" and path == "/collections":
        http(200, {"result": {"collections": [{"name": n} for n in sorted(state["collections"])]}})
    elif method == "POST" and path.endswith("/points/count") and name in state["collections"]:
        http(200, {"result": {"count": state["collections"][name]}})
    elif method == "DELETE" and name in state["collections"]:
        del state["collections"][name]; save(); http(200, {"result": True})
    else:
        http(404, {"status": {"error": "not found"}})
    sys.exit(0)
log.write("unexpected %r\n" % rest)
sys.exit(9)
"""


def _run(args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, env={**os.environ, **(env or {})}, capture_output=True, text=True, timeout=60)


def _backup(root: Path, counts: dict[str, int] = _COUNTS) -> Path:
    backup = root / "20261108T010000Z"
    (backup / "qdrant").mkdir(parents=True)
    collections = {}
    for name, points in counts.items():
        data = name.encode()
        (backup / "qdrant" / f"{name}.snapshot").write_bytes(data)
        collections[name] = {"file": f"qdrant/{name}.snapshot", "points": points,
                             "sha256": hashlib.sha256(data).hexdigest()}
    manifest = {"format": "rag-assistant-backup/1", "created_at": "20261108T010000Z",
                "mariadb": {"file": "mariadb.sql.gz", "tables": {}, "alembic_heads": []},
                "qdrant": {"collections": collections}, "volumes": {}}
    (backup / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    sealed = _run([_BASH, "-c", f'source "{_LIB}"; py write-sums "$1"', "py", str(backup)])
    assert sealed.returncode == 0, sealed.stderr
    return backup


def _stack(tmp_path: Path, *, running: str = "mariadb-rag qdrant", counts: dict[str, int] = _COUNTS) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "docker"
    stub.write_text(_STUB)
    stub.chmod(0o755)
    (tmp_path / "compose.yml").write_text("services: {}\n")
    (tmp_path / "state.json").write_text(json.dumps({"collections": dict(counts)}))
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STUB_RUNNING": running,
        "STUB_STATE": str(tmp_path / "state.json"), "STUB_LOG": str(tmp_path / "docker.log"),
        "RAG_COMPOSE_FILE": str(tmp_path / "compose.yml"), "RAG_ENV_FILE": "", "RAG_ROOT": str(tmp_path / "root"),
    }


def _collections(env: dict[str, str]) -> dict[str, int]:
    return json.loads(Path(env["STUB_STATE"]).read_text())["collections"]


def _calls(env: dict[str, str]) -> list[str]:
    path = Path(env["STUB_LOG"])
    return path.read_text().splitlines() if path.exists() else []


def test_the_script_parses_and_is_strict_and_executable() -> None:
    assert _run([_BASH, "-n", str(_SCRIPT)]).returncode == 0
    text = _SCRIPT.read_text(encoding="utf-8")
    assert "set -Eeuo pipefail" in text and os.access(_SCRIPT, os.X_OK)
    # Its names are the production stack's own.
    assert "qdrant-init" in _COMPOSE["services"] and "qdrant" in _COMPOSE["services"]


def test_without_yes_it_only_verifies_the_backup_and_prints_the_plan(tmp_path: Path) -> None:
    env = _stack(tmp_path)
    result = _run([_BASH, str(_SCRIPT), "--backup", str(_backup(tmp_path))], env)
    assert result.returncode == 0, result.stderr
    assert "nothing was contacted" in result.stdout
    for name in (*_HYBRID, *_DENSE):
        assert f"DELETE /collections/{name}" in result.stdout
    assert "restore.sh --only qdrant --replace-collections" in result.stdout
    assert _calls(env) == [] and _collections(env) == _COUNTS


def test_with_yes_it_drops_all_four_and_recreates_only_the_empty_hybrid_pair(tmp_path: Path) -> None:
    env = _stack(tmp_path)
    result = _run([_BASH, str(_SCRIPT), "--backup", str(_backup(tmp_path)), "--yes"], env)
    assert result.returncode == 0, result.stderr
    assert _collections(env) == {name: 0 for name in _HYBRID}
    calls = _calls(env)
    deletes = [call for call in calls if call.startswith("qdrant DELETE")]
    assert sorted(deletes) == sorted(f"qdrant DELETE /collections/{name}" for name in (*_HYBRID, *_DENSE))
    # Every count is checked before the first delete, and init runs after the last.
    first_delete = calls.index(deletes[0])
    assert all(calls.index(f"qdrant POST /collections/{name}/points/count") < first_delete for name in (*_HYBRID, *_DENSE))
    assert calls.index("qdrant-init") > calls.index(deletes[-1])


def test_a_count_that_differs_from_the_backup_deletes_nothing(tmp_path: Path) -> None:
    env = _stack(tmp_path, counts={**_COUNTS, "student_materials_hybrid_v1": 8})
    result = _run([_BASH, str(_SCRIPT), "--backup", str(_backup(tmp_path)), "--yes"], env)
    assert result.returncode == 1
    assert "nothing was deleted" in result.stderr
    assert not any(call.startswith("qdrant DELETE") for call in _calls(env))


@pytest.mark.parametrize("writers", ["api library-worker", "retirement"])
def test_running_writers_are_refused_before_any_qdrant_call(tmp_path: Path, writers: str) -> None:
    env = _stack(tmp_path, running=f"mariadb-rag qdrant {writers}")
    result = _run([_BASH, str(_SCRIPT), "--backup", str(_backup(tmp_path)), "--yes"], env)
    assert result.returncode == 1 and "stop the writers first" in result.stderr
    assert not any(call.startswith("qdrant") for call in _calls(env))


def test_a_backup_without_all_four_collections_or_with_a_changed_byte_is_refused(tmp_path: Path) -> None:
    env = _stack(tmp_path)
    partial = _backup(tmp_path / "a", counts={name: _COUNTS[name] for name in _HYBRID})
    result = _run([_BASH, str(_SCRIPT), "--backup", str(partial), "--yes"], env)
    assert result.returncode == 1 and "has no collection university_materials" in result.stderr
    damaged = _backup(tmp_path / "b")
    (damaged / "qdrant" / "student_materials.snapshot").write_bytes(b"changed")
    result = _run([_BASH, str(_SCRIPT), "--backup", str(damaged), "--yes"], env)
    assert result.returncode == 1 and "checksum mismatch" in result.stderr
    assert _calls(env) == []


def test_a_repeated_run_accepts_collections_already_dropped(tmp_path: Path) -> None:
    counts = {name: points for name, points in _COUNTS.items() if name not in _DENSE}
    env = _stack(tmp_path, counts=counts)
    result = _run([_BASH, str(_SCRIPT), "--backup", str(_backup(tmp_path)), "--yes"], env)
    assert result.returncode == 0, result.stderr
    assert _collections(env) == {name: 0 for name in _HYBRID}


def test_usage_errors_exit_two(tmp_path: Path) -> None:
    assert _run([_BASH, str(_SCRIPT)]).returncode == 2
    assert _run([_BASH, str(_SCRIPT), "--backup"]).returncode == 2
    assert _run([_BASH, str(_SCRIPT), "--force", "--backup", str(tmp_path)]).returncode == 2


def test_the_runbook_runs_it_after_a_backup_with_the_writers_stopped() -> None:
    section = _RUNBOOK.split("### 5.5 ", 1)[1].split("\n## ", 1)[0]
    assert "tools/production/backup.sh" in section
    assert "tools/production/qdrant_rebuild.sh --backup" in section and "--yes" in section
    assert "restore.sh --only qdrant --replace-collections" in section
    assert section.index("backup.sh") < section.index("qdrant_rebuild.sh --backup")
