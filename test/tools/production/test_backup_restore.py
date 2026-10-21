"""Encrypted DR + external tombstone replay; no daemon/network required.

Keep the legacy dump/archive/content validation security regressions. Plaintext
backups and indefinite KEEP retention are replaced by explicit refusal/expiry.
"""
from __future__ import annotations

import ast
import gzip
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from infrastructure.production import dr, runtime_guard

_ROOT = Path(__file__).resolve().parents[3]
_TOOLS = _ROOT / 'tools/production'
_BACKUP, _RESTORE, _LIB = (_TOOLS / n for n in ('backup.sh','restore.sh','backup-lib.sh'))
_BASH = shutil.which('bash') or '/bin/bash'
_LIB_TEXT = _LIB.read_text()
_ALL_TEXT = '\n'.join(p.read_text() for p in (_BACKUP,_RESTORE,_LIB))


def _run(args: list[str], *, env: dict[str, str] | None = None, check: bool = False,
         input: bytes | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    full_env = {**os.environ, **(env or {})}
    result = subprocess.run(args, env=full_env, input=input, capture_output=True, timeout=timeout)
    out = subprocess.CompletedProcess(args, result.returncode,
                                      result.stdout.decode("utf-8", "replace"),
                                      result.stderr.decode("utf-8", "replace"))
    if check and out.returncode != 0:
        raise AssertionError(f"{args} -> {out.returncode}\n{out.stdout}\n{out.stderr}")
    return out


@pytest.mark.parametrize("script", [_BACKUP, _RESTORE, _LIB], ids=lambda p: p.name)
def test_the_scripts_parse(script: Path) -> None:
    _run([_BASH, "-n", str(script)], check=True)


@pytest.mark.parametrize("script", [_BACKUP, _RESTORE], ids=lambda p: p.name)
def test_the_entry_points_are_strict_and_executable(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    assert os.access(script, os.X_OK)
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -Eeuo pipefail\numask 077\n" in text


def test_the_alembic_version_table_is_the_one_the_migrations_write() -> None:
    tree = ast.parse((_ROOT / "alembic" / "env.py").read_text(encoding="utf-8"))
    (table,) = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "VERSION_TABLE" for t in node.targets)
    ]
    assert f'readonly ALEMBIC_VERSION_TABLE="{table}"' in _LIB_TEXT


def test_no_password_or_key_can_reach_a_command_line() -> None:
    for forbidden in ("MYSQL_PWD", "--password", " -p$", " -p\"", "QDRANT__SERVICE__API_KEY=", "RAVEN_LIBRARY_QDRANT_API_KEY"):
        assert forbidden not in _ALL_TEXT, forbidden
    # Every MariaDB client the scripts start reads the option file first.
    invocations = re.findall(r"^\s*(?:\|\s*)?(mariadb(?:-dump)?) (.*)$", _LIB_TEXT, re.MULTILINE)
    assert {tool for tool, _ in invocations} == {"mariadb", "mariadb-dump"}
    for tool, rest in invocations:
        assert rest.startswith('--defaults-extra-file="$d/client.cnf"'), (tool, rest)
    # The option file: private directory, umask 077, written by the printf
    # builtin from a `cat` of the Compose secret, removed on exit.
    prelude = _LIB_TEXT.split("MARIADB_PRELUDE <<'SH'", 1)[1].split("\nSH\n", 1)[0]
    assert "umask 077" in prelude and "d=$(mktemp -d)" in prelude
    assert "trap 'rm -rf \"$d\"' EXIT" in prelude
    assert "pw=$(cat /run/secrets/mariadb_root_password)" in prelude
    assert "printf '[client]\\nuser=root\\npassword=\"%s\"\\n' \"$pw\" > \"$d/client.cnf\"" in prelude
    # The Qdrant key is only ever the qdrant container's own variable.
    code = "\n".join(l for l in _ALL_TEXT.splitlines() if not l.lstrip().startswith("#"))
    assert code.count("QDRANT__SERVICE__API_KEY") == 2
    http = _LIB_TEXT.split("QDRANT_HTTP_SCRIPT <<'SH'", 1)[1].split("\nSH\n", 1)[0]
    assert "printf 'api-key: %s\\r\\n' \"$QDRANT__SERVICE__API_KEY\"" in http


def test_the_dump_is_consistent_and_of_our_database_only() -> None:
    dump = _LIB_TEXT.split("MARIADB_DUMP_SCRIPT <<'SH'", 1)[1].split("\nSH\n", 1)[0]
    for flag in ("--single-transaction", "--routines", "--triggers", "--events",
                 "--skip-extended-insert", "--hex-blob", '"$MARIADB_DATABASE"'):
        assert flag in dump, flag
    for flag in ("--all-databases", "--databases", "--lock-all-tables"):
        assert flag not in dump, flag


_TRICKY = "سطر\\nINSERT INTO `items` VALUES (99);\\n'' \\\\ end"


_DUMP = f"""-- MariaDB dump 10.19
/*!40101 SET NAMES utf8mb4 */;
DROP TABLE IF EXISTS `rag_alembic_version`;
CREATE TABLE `rag_alembic_version` (
  `version_num` varchar(64) NOT NULL
) ENGINE=InnoDB;
set autocommit=0;
INSERT INTO `rag_alembic_version` VALUES ('20261019_p4');
commit;
CREATE TABLE `items` (
  `id` int(11) NOT NULL
) ENGINE=InnoDB;
INSERT INTO `items` VALUES (1,'{_TRICKY}');
INSERT INTO `items` VALUES (2,'b');
INSERT INTO `items` VALUES (3,'c');
CREATE TABLE `empty` (
  `id` int(11) NOT NULL
) ENGINE=InnoDB;
-- Dump completed on 2026-10-13  3:00:00
"""


def _helper(*args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[str]:
    return _run([_BASH, "-c", f'source "{_LIB}"; py "$@"', "py", *args], input=stdin)


def test_the_dump_parser_counts_rows_by_statement_not_by_size(tmp_path: Path) -> None:
    path = tmp_path / "mariadb.sql.gz"
    path.write_bytes(gzip.compress(_DUMP.encode("utf-8")))
    result = _helper("dump-summary", str(path), "rag_alembic_version")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "tables": {"empty": 0, "items": 3, "rag_alembic_version": 1},
        "alembic_heads": ["20261019_p4"],
    }


_DUMP_SHAPES = """-- MariaDB dump 10.19
CREATE TABLE `gen` (
  `id` int(11) NOT NULL,
  `a` int(11) DEFAULT NULL,
  `b` int(11) GENERATED ALWAYS AS (`a` * 2) VIRTUAL
) ENGINE=InnoDB;
INSERT INTO `gen` (`id`, `a`) VALUES (1,1);
INSERT INTO `gen` (`id`,`a`) VALUES (2,'x) VALUES (');
CREATE TABLE `audit_log` (
  `item_id` int(11) NOT NULL
) ENGINE=InnoDB;
INSERT INTO `audit_log` VALUES (7);
DELIMITER ;;
/*!50003 CREATE*/ /*!50017 DEFINER=`root`@`localhost`*/ /*!50003 TRIGGER t AFTER INSERT ON gen FOR EACH ROW
INSERT INTO audit_log (item_id) VALUES (NEW.id) */;;
DELIMITER ;
-- Dump completed on 2026-10-13  3:00:00
"""


def test_the_dump_parser_counts_column_list_inserts_and_skips_trigger_bodies(tmp_path: Path) -> None:
    path = tmp_path / "mariadb.sql.gz"
    path.write_bytes(gzip.compress(_DUMP_SHAPES.encode("utf-8")))
    result = _helper("dump-summary", str(path), "rag_alembic_version")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"tables": {"audit_log": 1, "gen": 2}, "alembic_heads": []}


@pytest.mark.parametrize("line", [
    "INSERT IGNORE INTO `gen` VALUES (3,3,6);",
    "INSERT INTO `gen` (a) VALUES (3);",
    "INSERT  INTO `gen` VALUES (3,3,6);",
    "insert into `gen` values (3,3,6);",
])
def test_the_dump_parser_fails_on_an_insert_it_does_not_know(tmp_path: Path, line: str) -> None:
    """A row statement in a shape the parser does not know fails loudly
    instead of being counted as zero rows (and failing every restore later)."""
    dump = _DUMP_SHAPES.replace("DELIMITER ;;", line + "\nDELIMITER ;;")
    path = tmp_path / "mariadb.sql.gz"
    path.write_bytes(gzip.compress(dump.encode("utf-8")))
    result = _helper("dump-summary", str(path), "rag_alembic_version")
    assert result.returncode == 1 and "does not know" in result.stderr, result.stderr


def test_the_dump_parser_refuses_a_dump_cut_inside_a_trigger_body(tmp_path: Path) -> None:
    dump = _DUMP_SHAPES.replace("DELIMITER ;\n", "")
    path = tmp_path / "mariadb.sql.gz"
    path.write_bytes(gzip.compress(dump.encode("utf-8")))
    result = _helper("dump-summary", str(path), "rag_alembic_version")
    assert result.returncode == 1 and "DELIMITER" in result.stderr


def test_the_dump_parser_refuses_a_truncated_dump(tmp_path: Path) -> None:
    path = tmp_path / "mariadb.sql.gz"
    path.write_bytes(gzip.compress(_DUMP.rsplit("-- Dump completed", 1)[0].encode("utf-8")))
    result = _helper("dump-summary", str(path), "rag_alembic_version")
    assert result.returncode == 1 and "truncated" in result.stderr


def _tar_gz(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo("./" + name)
            info.size = len(data)
            info.uid = info.gid = 10001
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _fake_backup(root: Path) -> Path:
    """A backup laid out exactly as backup.sh writes one, sealed by its helper."""
    b = root / "20261013T030000Z"
    (b / "qdrant").mkdir(parents=True)
    (b / "volumes").mkdir()
    (b / "mariadb.sql.gz").write_bytes(gzip.compress(_DUMP.encode("utf-8")))
    snapshot = secrets.token_bytes(256)
    (b / "qdrant" / "university_materials_hybrid_v1.snapshot").write_bytes(snapshot)
    files = {"private/u1/a.pdf": b"%PDF-1.7 a", "academic/c1/محاضرة.pptx": b"pptx", "empty": b""}
    (b / "volumes" / "library-originals.tar.gz").write_bytes(_tar_gz(files))
    listing = "".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in sorted(files.items()))
    (b / "volumes" / "library-originals.sha256").write_text(listing, encoding="utf-8")
    manifest = {
        "format": "rag-assistant-backup/1",
        "created_at": "20261013T030000Z",
        "mariadb": {"file": "mariadb.sql.gz", "tables": {"empty": 0, "items": 3, "rag_alembic_version": 1},
                    "alembic_heads": ["20261019_p4"]},
        "qdrant": {"collections": {"university_materials_hybrid_v1": {
            "file": "qdrant/university_materials_hybrid_v1.snapshot", "points": 12,
            "sha256": hashlib.sha256(snapshot).hexdigest()}}},
        "volumes": {
            "library-originals": {"present": True, "file": "volumes/library-originals.tar.gz",
                                  "listing": "volumes/library-originals.sha256", "files": 3},
            "lms-sync-reports": {"present": False},
        },
    }
    (b / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert _helper("write-sums", str(b)).returncode == 0
    return b


def test_verify_only_accepts_an_intact_backup(tmp_path: Path) -> None:
    result = _verify(_fake_backup(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "the backup is intact" in result.stderr


def _reseal(b: Path) -> None:
    assert _helper("write-sums", str(b)).returncode == 0


@pytest.mark.parametrize("damage, message", [
    ("flip-byte", "checksum mismatch"),
    ("remove-file", "missing"),
    ("unlisted-file", "not listed"),
    ("truncate-dump", "truncated"),
    ("manifest-rows", "differ from the manifest"),
    ("archive-content", "file content markers differ"),
    ("unknown-format", "unknown backup format"),
    ("not-a-backup-name", "not a complete backup"),
    ("manifest-escape-volume", "unexpected files for volume"),
    ("manifest-escape-snapshot", "unexpected snapshot file"),
    ("manifest-escape-dump", "unexpected dump file"),
    ("manifest-dotted-collection", "unexpected collection name"),
    ("manifest-unknown-volume", "unknown volume key"),
    ("archive-escape", "unsafe path"),
])
def test_verify_only_refuses_a_damaged_backup(tmp_path: Path, damage: str, message: str) -> None:
    b = _fake_backup(tmp_path)
    if damage == "flip-byte":
        p = b / "qdrant" / "university_materials_hybrid_v1.snapshot"
        data = bytearray(p.read_bytes())
        data[100] ^= 1
        p.write_bytes(bytes(data))
    elif damage == "remove-file":
        (b / "volumes" / "library-originals.sha256").unlink()
    elif damage == "unlisted-file":
        (b / "volumes" / "extra.txt").write_text("x")
    elif damage == "truncate-dump":
        (b / "mariadb.sql.gz").write_bytes(gzip.compress(_DUMP.split("CREATE TABLE `empty`")[0].encode()))
        _reseal(b)
    elif damage == "manifest-rows":
        m = json.loads((b / "manifest.json").read_text())
        m["mariadb"]["tables"]["items"] = 4
        (b / "manifest.json").write_text(json.dumps(m))
        _reseal(b)
    elif damage == "archive-content":
        p = b / "volumes" / "library-originals.sha256"
        p.write_text(p.read_text().replace(hashlib.sha256(b"pptx").hexdigest(), "0" * 64))
        _reseal(b)
    elif damage == "unknown-format":
        m = json.loads((b / "manifest.json").read_text())
        m["format"] = "rag-assistant-backup/0"
        (b / "manifest.json").write_text(json.dumps(m))
        _reseal(b)
    elif damage == "not-a-backup-name":
        b = b.rename(b.with_name("20261013T030000Z.partial"))
    elif damage.startswith("manifest-"):
        m = json.loads((b / "manifest.json").read_text())
        if damage == "manifest-escape-volume":
            m["volumes"]["library-originals"]["file"] = "../../etc/passwd"
        elif damage == "manifest-escape-snapshot":
            m["qdrant"]["collections"]["university_materials_hybrid_v1"]["file"] = "/etc/shadow"
        elif damage == "manifest-escape-dump":
            m["mariadb"]["file"] = "../mariadb.sql.gz"
        elif damage == "manifest-dotted-collection":
            m["qdrant"]["collections"]["a.b"] = {"file": "qdrant/a.b.snapshot", "points": 0, "sha256": "0" * 64}
        elif damage == "manifest-unknown-volume":
            m["volumes"]["etc"] = {"present": False}
        (b / "manifest.json").write_text(json.dumps(m))
        _reseal(b)
    elif damage == "archive-escape":
        (b / "volumes" / "library-originals.tar.gz").write_bytes(_tar_gz({"../outside": b"x"}))
        _reseal(b)
    result = _verify(b)
    assert result.returncode == 1, result.stderr
    assert ('content validation refused' in result.stderr) or message in result.stderr


def test_the_post_restore_comparisons_refuse_any_difference(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"mariadb": {"tables": {"a": 2, "b`x": 0}}}))
    sql = _helper("count-sql", str(manifest)).stdout
    assert "SELECT 'a', COUNT(*) FROM `a`" in sql and "SELECT 'b`x', COUNT(*) FROM `b``x`" in sql
    good = tmp_path / "good.tsv"
    good.write_text("a\t2\nb`x\t0\n")
    assert _helper("compare-tables", str(manifest), str(good)).returncode == 0
    for name, body in {"rows": "a\t3\nb`x\t0\n", "missing": "a\t2\n",
                       "extra": "a\t2\nb`x\t0\nstray\t-1\n"}.items():
        bad = tmp_path / f"{name}.tsv"
        bad.write_text(body)
        result = _helper("compare-tables", str(manifest), str(bad))
        assert result.returncode == 1 and "content markers differ" in result.stderr, name
    expected = tmp_path / "expected.sha256"
    expected.write_text(f"{'a' * 64}  x/1\n{'b' * 64}  y\n")
    for body, ok in ((f"{'b' * 64}  ./y\n{'a' * 64}  ./x/1\n", True),      # order and ./ do not matter
                     (f"{'a' * 64}  ./x/1\n", False),                       # a file is missing
                     (f"{'a' * 64}  ./x/1\n{'c' * 64}  ./y\n", False),      # a file changed
                     (f"{'a' * 64}  ./x/1\n{'b' * 64}  ./y\n{'d' * 64}  ./z\n", False)):  # one more
        actual = tmp_path / "actual.sha256"
        actual.write_text(body)
        assert (_helper("compare-listings", str(expected), str(actual)).returncode == 0) is ok, body


def _environment(tmp):
    key = tmp / 'backup.key'
    if not key.exists():
        key.write_text(secrets.token_hex(64) + '\n')
        key.chmod(0o600)
    scratch = tmp / 'scratch'
    scratch.mkdir(exist_ok=True, mode=0o700)
    return {'RAG_BACKUP_KEY_FILE': str(key), 'RAG_DR_SCRATCH_DIR': str(scratch)}


def _verify(backup):
    env = _environment(backup.parent)
    directory = backup.parent / 'encrypted'
    directory.mkdir(exist_ok=True)
    sealed = directory / backup.name
    dr.seal(backup, sealed, Path(env['RAG_BACKUP_KEY_FILE']))
    return _run([_BASH, str(_RESTORE), '--verify-only', str(sealed)], env=env)


@pytest.mark.parametrize('damage', ['plaintext', 'ciphertext', 'mac', 'wrong-key', 'symlink'])
def test_untrusted_or_plaintext_backups_refused_before_target(tmp_path, damage):
    source = _fake_backup(tmp_path)
    env = _environment(tmp_path)
    sealed = tmp_path / 'encrypted' / source.name
    sealed.parent.mkdir()
    dr.seal(source, sealed, Path(env['RAG_BACKUP_KEY_FILE']))
    if damage == 'plaintext':
        sealed = source
    elif damage == 'ciphertext':
        value = bytearray((sealed / 'payload.enc').read_bytes())
        value[-1] ^= 1
        (sealed / 'payload.enc').write_bytes(value)
    elif damage == 'mac':
        (sealed / 'envelope.json').write_text('{}')
    elif damage == 'wrong-key':
        Path(env['RAG_BACKUP_KEY_FILE']).write_text(secrets.token_hex(64))
    else:
        (sealed / 'payload.enc').unlink()
        (sealed / 'payload.enc').symlink_to(source / 'mariadb.sql.gz')
    result = _run([_BASH, str(_RESTORE), '--verify-only', str(sealed)], env=env)
    assert result.returncode != 0
    assert 'DR operation refused' in result.stderr
    assert not list(Path(env['RAG_DR_SCRATCH_DIR']).iterdir())


def test_encryption_roundtrip_independent_key_and_no_plaintext(tmp_path):
    source = _fake_backup(tmp_path)
    env = _environment(tmp_path)
    sealed = tmp_path / 'sealed'
    dr.seal(source, sealed, Path(env['RAG_BACKUP_KEY_FILE']))
    assert {p.name for p in sealed.iterdir()} == {'payload.enc', 'envelope.json'}
    assert b'CREATE TABLE' not in (sealed / 'payload.enc').read_bytes()
    target = tmp_path / 'restored'
    dr.unseal(sealed, target, Path(env['RAG_BACKUP_KEY_FILE']))
    assert {p.relative_to(source): p.read_bytes() for p in source.rglob('*') if p.is_file()} == {p.relative_to(target): p.read_bytes() for p in target.rglob('*') if p.is_file()}


def test_retention_expires_labelled_derivatives_and_keeps_unrelated_files(tmp_path):
    now = datetime.now(timezone.utc)
    for days in (0, 1, 2, 31, 45):
        name = (now - timedelta(days=days)).strftime('%Y%m%dT%H%M%SZ')
        directory = tmp_path / name
        directory.mkdir()
        (directory / 'envelope.json').write_text('{}')
        (directory / 'payload.enc').write_bytes(b'ciphertext')
        (directory / 'KEEP').write_text('pre-upgrade')
    unrelated = tmp_path / 'unrelated'
    unrelated.mkdir()
    link = tmp_path / '20000101T000000Z'
    link.symlink_to(unrelated, target_is_directory=True)
    dr.prune(tmp_path, 2)
    assert len([p for p in tmp_path.iterdir() if p.is_dir() and not p.is_symlink()]) == 3
    assert unrelated.is_dir() and link.is_symlink()
    assert all((now - datetime.strptime(p.name, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)).days < 30 for p in tmp_path.iterdir() if p.name[0].isdigit() and not p.is_symlink())


def test_restore_fence_requires_current_complete_replay(tmp_path, monkeypatch):
    directory = tmp_path / 'external-journal'
    directory.mkdir()
    journal = directory / 'tombstones.jsonl'
    journal.write_text('{"sequence":1,"resource_ref":"opaque-ref"}\n')
    journal.chmod(0o600)
    dr.fence(directory)
    with pytest.raises(OSError):
        runtime_guard.check(directory)
    receipt = tmp_path / 'receipt.json'
    state = dr.journal_state(directory)
    monkeypatch.setattr(dr, 'readiness_proof', lambda: {**dr.journal_state(directory), 'format': dr.READINESS_FORMAT,
                        'schema_revision': dr.SCHEMA_REVISION,
                        'pins': {'ASSISTANT_PIN_MANIFEST_FILE': '1' * 64, 'ASSISTANT_RETRIEVAL_MANIFEST_FILE': '2' * 64}})
    receipt.write_text(json.dumps({**state, 'reconciled': True, 'writers_drained': True, 'readback_verified': True}))
    receipt.chmod(0o600)
    dr.approve(directory, receipt)
    runtime_guard.check(directory, '100.100.100.10')
    journal.write_text(journal.read_text() + '{"sequence":2,"resource_ref":"second-ref"}\n')
    with pytest.raises(ValueError):
        runtime_guard.check(directory)
    with pytest.raises(ValueError):
        dr.approve(directory, receipt)
    with pytest.raises(ValueError):
        runtime_guard.check(directory, '0.0.0.0')


@pytest.mark.parametrize('reason', ['gap', 'bad-receipt', 'unsafe-journal'])
def test_incomplete_replay_cannot_clear_restore_fence(tmp_path, reason):
    journal = tmp_path / 'tombstones.jsonl'
    journal.write_text('{"sequence":1,"resource_ref":"ref"}\n')
    journal.chmod(0o600)
    if reason == 'gap':
        journal.write_text('{"sequence":2,"resource_ref":"ref"}\n')
    elif reason == 'unsafe-journal':
        journal.chmod(0o644)
    receipt = tmp_path / 'receipt.json'
    receipt.write_text('{}')
    receipt.chmod(0o600)
    with pytest.raises(ValueError):
        dr.approve(tmp_path, receipt)
    assert not (tmp_path / 'readers-ready.json').exists()


def fake_environment(tmp_path):
    import base64
    env = _environment(tmp_path)
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    docker = bin_dir / 'docker'
    fake = Path(__file__).with_name('fake_docker.py')
    # Use the same Python interpreter as pytest, independent of host PATH.
    docker.write_text('#!/bin/sh\nexec ' + "'" + sys.executable + "' '" + str(fake) + "' \"$@\"\n")
    docker.chmod(0o755)
    data = {'running': ['mariadb-rag', 'qdrant', 'api', 'dispatcher', 'library-worker', 'mediated-writer'], 'rows': ['deleted-ref', 'kept-ref'], 'collections': {'c1': {'points': ['deleted-ref', 'kept-ref']}}, 'volumes': {'rag-assistant-library-originals': {'deleted-ref/a.pdf': base64.b64encode(b'original-deleted').decode(), 'kept-ref/b.pdf': base64.b64encode(b'original-kept').decode()}, 'rag-assistant-lms-sync-reports': {}}, 'initialized': True}
    state = tmp_path / 'daemon.json'
    state.write_text(json.dumps(data))
    backups = tmp_path / 'backups'
    backups.mkdir(mode=0o700)
    journal_dir = tmp_path / 'external-journal'
    journal_dir.mkdir(mode=0o700)
    journal = journal_dir / 'tombstones.jsonl'
    journal.write_text('')
    journal.chmod(0o600)
    (tmp_path / 'compose.yml').write_text('services: {}')
    return {**env, 'PATH': str(bin_dir) + os.pathsep + os.environ['PATH'], 'FAKE_DOCKER_DR_STATE': str(state), 'FAKE_DOCKER_LOG': str(tmp_path / 'docker.jsonl'), 'RAG_BACKUP_DIR': str(backups), 'RAG_ROOT': str(tmp_path), 'RAG_ENV_FILE': '', 'RAG_RELEASE_ENV': '', 'RAG_COMPOSE_FILE': str(tmp_path / 'compose.yml'), 'RAG_DR_STATE_DIR': str(journal_dir)}


def test_encrypted_fake_docker_restore_reapplies_post_backup_tombstone_before_start(tmp_path):
    env = fake_environment(tmp_path)
    result = _run([_BASH, str(_BACKUP), '--min-free-mb', '0'], env=env)
    assert result.returncode == 0, result.stderr
    backup = Path(result.stdout.strip().splitlines()[-1])
    assert {p.name for p in backup.iterdir()} == {'payload.enc', 'envelope.json'}
    state_path = Path(env['FAKE_DOCKER_DR_STATE'])
    state = json.loads(state_path.read_text())
    assert set(state['running']) >= {'api', 'dispatcher', 'library-worker', 'mediated-writer'}
    # A deletion AFTER the backup must survive rollback of all three stores.
    journal_dir = Path(env['RAG_DR_STATE_DIR'])
    (journal_dir / 'tombstones.jsonl').write_text('{"sequence":1,"resource_ref":"deleted-ref"}\n')
    state.update({'running': ['mariadb-rag', 'qdrant'], 'initialized': False, 'rows': [], 'collections': {}, 'volumes': {name: {} for name in state['volumes']}})
    state_path.write_text(json.dumps(state))
    result = _run([_BASH, str(_RESTORE), str(backup)], env=env)
    assert result.returncode == 0, result.stderr
    restored = json.loads(state_path.read_text())
    assert restored['rows'] == ['kept-ref']
    assert restored['collections']['c1']['points'] == ['kept-ref']
    assert set(restored['volumes']['rag-assistant-library-originals']) == {'kept-ref/b.pdf'}
    assert restored['running'] == ['mariadb-rag', 'qdrant']
    runtime_guard.check(journal_dir)
    calls = [json.loads(line) for line in Path(env['FAKE_DOCKER_LOG']).read_text().splitlines()]
    commands = [c[c.index('-f') + 2:] for c in calls if c[0] == 'compose']
    assert ['stop', 'api', 'dispatcher', 'library-worker', 'mediated-writer'] in commands
    assert sum('--restore-reconcile' in c for c in commands) == 1


@pytest.mark.parametrize('failure', ['running-reader', 'replay'])
def test_restore_failure_keeps_readers_fenced_and_never_starts_them(tmp_path, failure):
    env = fake_environment(tmp_path)
    result = _run([_BASH, str(_BACKUP), '--min-free-mb', '0'], env=env)
    assert result.returncode == 0, result.stderr
    backup = Path(result.stdout.strip().splitlines()[-1])
    state_path = Path(env['FAKE_DOCKER_DR_STATE'])
    state = json.loads(state_path.read_text())
    state.update({'running': ['mariadb-rag', 'qdrant'] + (['api'] if failure == 'running-reader' else []), 'initialized': False, 'rows': [], 'collections': {}, 'volumes': {name: {} for name in state['volumes']}})
    state_path.write_text(json.dumps(state))
    log = Path(env['FAKE_DOCKER_LOG'])
    log.write_text('')
    if failure == 'replay':
        env['FAKE_DOCKER_DR_FAIL'] = 'replay'
    result = _run([_BASH, str(_RESTORE), str(backup)], env=env)
    assert result.returncode != 0
    assert not (Path(env['RAG_DR_STATE_DIR']) / 'readers-ready.json').exists()
    assert not any('"start"' in line for line in log.read_text().splitlines())


@pytest.mark.parametrize('target', ['/run/secrets/private', 'private/u1/a.pdf', 'missing-target', '../../outside'])
def test_volume_symlinks_refused_inside_authenticated_envelope(tmp_path, target):
    backup = _fake_backup(tmp_path)
    archive = backup / 'volumes/library-originals.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        link = tarfile.TarInfo('./link')
        link.type = tarfile.SYMTYPE
        link.linkname = target
        tar.addfile(link)
    _reseal(backup)
    result = _verify(backup)
    assert result.returncode != 0 and 'content validation refused' in result.stderr


def test_failed_backup_restarts_all_writers_and_removes_partial(tmp_path):
    env = fake_environment(tmp_path)
    env['FAKE_DOCKER_DR_FAIL'] = 'stop'
    result = _run([_BASH, str(_BACKUP), '--min-free-mb', '0'], env=env)
    assert result.returncode != 0
    assert all(p.name.startswith('.') for p in Path(env['RAG_BACKUP_DIR']).iterdir())
    assert not list(Path(env['RAG_DR_SCRATCH_DIR']).iterdir())
    state = json.loads(Path(env['FAKE_DOCKER_DR_STATE']).read_text())
    assert set(state['running']) >= {'api', 'dispatcher', 'library-worker', 'mediated-writer'}


def test_backups_lock_refuses_concurrent_holder(tmp_path):
    env = fake_environment(tmp_path)
    lock = Path(env['RAG_BACKUP_DIR']) / '.backup.lock'
    if shutil.which('flock'):
        pytest.skip('directory PID lock regression is for hosts without flock')
    lock.mkdir()
    (lock / 'pid').write_text(str(os.getpid()))
    result = _run([_BASH, str(_BACKUP), '--min-free-mb', '0'], env=env)
    assert result.returncode != 0 and 'another backup holds' in result.stderr


def test_live_dr_fixture_keeps_trusted_writer_separate_from_sandbox():
    import yaml  # noqa: PLC0415 - fixture-only parser
    config = yaml.safe_load(Path(__file__).with_name('backup-test.compose.yml').read_text())
    services = config['services']
    assert services['library-worker']['network_mode'] == 'none'
    assert 'env_file' not in services['library-worker']
    assert services['mediated-writer']['environment']['RAVEN_LIBRARY_QDRANT_API_KEY_FILE'] == '/run/secrets/qdrant-write.key'
    assert not any(service.get('ports') for service in services.values())
