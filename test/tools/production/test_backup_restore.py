"""Pin tools/production/{backup,restore}.sh (M13 P4, RUNBOOK.md §5).

Without Docker (always):

* the scripts parse, and every constant they share with the production stack
  (service names, volume names, the helper image, Qdrant's snapshots path,
  the Alembic version table) is the value the Compose file and alembic/env.py
  really use;
* no password or API key can reach a command line: every MariaDB client
  reads a 0600 option file written inside its container, and the Qdrant key
  is expanded only inside the qdrant container;
* the dump is consistent and of our database only;
* retention deletes only the oldest complete ``<timestamp>`` directories,
  nothing else in the backups directory and nothing outside it;
* ``restore.sh --verify-only`` accepts an intact backup and refuses a changed
  byte, a missing or unlisted file, a truncated dump, and a manifest that
  disagrees with the dump or with an archive;
* the dump parser counts rows by content, not by size, including values
  that contain newlines, quotes and the text of an INSERT statement.

With ``RAG_BACKUP_LIVE_E2E=1`` (and Docker): a real round trip on two
disposable stacks (``backup-test.compose.yml``, projects ``rag-backup-test``
and ``rag-backup-test-restore``, no published port): seed MariaDB, Qdrant and
both file volumes, back up, restore into the empty second stack, compare the
content markers independently, refuse a second restore into the now
non-empty stack, then ``down -v`` both projects.
"""
from __future__ import annotations

import ast
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tarfile

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[3]
_TOOLS = _ROOT / "tools" / "production"
_BACKUP = _TOOLS / "backup.sh"
_RESTORE = _TOOLS / "restore.sh"
_LIB = _TOOLS / "backup-lib.sh"
_COMPOSE = yaml.safe_load((_ROOT / "infrastructure" / "production" / "compose.yml").read_text(encoding="utf-8"))
_FIXTURE = Path(__file__).with_name("backup-test.compose.yml")
_RUNBOOK = (_ROOT / "infrastructure" / "production" / "RUNBOOK.md").read_text(encoding="utf-8")
_BASH = shutil.which("bash") or "/bin/bash"
_LIB_TEXT = _LIB.read_text(encoding="utf-8")
_ALL_TEXT = "\n".join(p.read_text(encoding="utf-8") for p in (_BACKUP, _RESTORE, _LIB))


def _lib_value(name: str) -> str:
    (value,) = re.findall(rf"^(?:readonly )?{name}=(?:\$\{{{name}:-)?\"?([^\"}}\n]*)", _LIB_TEXT, re.MULTILINE)
    return value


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


# --- static: syntax and shared constants ---------------------------------------


@pytest.mark.parametrize("script", [_BACKUP, _RESTORE, _LIB], ids=lambda p: p.name)
def test_the_scripts_parse(script: Path) -> None:
    _run([_BASH, "-n", str(script)], check=True)


@pytest.mark.parametrize("script", [_BACKUP, _RESTORE], ids=lambda p: p.name)
def test_the_entry_points_are_strict_and_executable(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    assert os.access(script, os.X_OK)
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -Eeuo pipefail\numask 077\n" in text


def test_the_shared_constants_are_the_production_stacks_own() -> None:
    services = _COMPOSE["services"]
    assert _lib_value("MARIADB_SERVICE") in services
    assert _lib_value("QDRANT_SERVICE") in services
    for writer in _lib_value("WRITER_SERVICES").split():
        assert writer in services
    # The writers are exactly the services that mount a writable data volume
    # or reach MariaDB/Qdrant with the app image.
    assert set(_lib_value("WRITER_SERVICES").split()) == {"api", "dispatcher", "library-worker"}
    volumes = _COMPOSE["volumes"]
    assert _lib_value("RAG_ORIGINALS_VOLUME") == volumes["rag-library-originals"]["name"]
    assert _lib_value("RAG_LMS_REPORTS_VOLUME") == volumes["rag-lms-sync-reports"]["name"]
    assert _lib_value("RAG_COMPOSE_PROJECT") == _COMPOSE["name"]
    assert _lib_value("RAG_HELPER_IMAGE") == services["originals-init"]["image"]
    assert services["qdrant"]["environment"]["QDRANT__STORAGE__SNAPSHOTS_PATH"] == "/qdrant/snapshots"
    assert "rag-qdrant-snapshots:/qdrant/snapshots" in services["qdrant"]["volumes"]
    assert services["mariadb-rag"]["environment"]["MARIADB_ROOT_PASSWORD_FILE"] == "/run/secrets/mariadb_root_password"
    assert "MARIADB_DATABASE" in services["mariadb-rag"]["environment"]


def test_the_alembic_version_table_is_the_one_the_migrations_write() -> None:
    tree = ast.parse((_ROOT / "alembic" / "env.py").read_text(encoding="utf-8"))
    (table,) = [
        node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "VERSION_TABLE" for t in node.targets)
    ]
    assert _lib_value("ALEMBIC_VERSION_TABLE") == table


def test_the_disposable_stack_copies_the_production_contract() -> None:
    fixture = yaml.safe_load(_FIXTURE.read_text(encoding="utf-8"))
    prod = _COMPOSE["services"]
    for name in ("mariadb-rag", "qdrant"):
        svc = fixture["services"][name]
        assert svc["image"] == prod[name]["image"], name
        assert "ports" not in svc, name
        assert svc["networks"] == ["backend"]
    assert fixture["networks"]["backend"]["internal"] is True
    assert fixture["services"]["volumes-init"]["network_mode"] == "none"
    for key in ("MARIADB_ROOT_PASSWORD_FILE", "MARIADB_DATABASE"):
        assert fixture["services"]["mariadb-rag"]["environment"][key] == prod["mariadb-rag"]["environment"][key]
    assert (fixture["services"]["qdrant"]["environment"]["QDRANT__STORAGE__SNAPSHOTS_PATH"]
            == prod["qdrant"]["environment"]["QDRANT__STORAGE__SNAPSHOTS_PATH"])
    assert fixture["services"]["qdrant"]["healthcheck"]["test"] == prod["qdrant"]["healthcheck"]["test"]


# --- static: secrets never in a command line ---------------------------------------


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


def test_every_delete_is_confined_to_the_backups_directory_or_a_private_temp() -> None:
    deletes = sorted(set(re.findall(r"rm -r?f[^\n]*", _ALL_TEXT)))
    assert deletes == sorted({
        'rm -f -- "\\$d/rag-restore/\\$1.snapshot"',
        "rm -rf \"$d\"' EXIT",
        'rm -rf -- "$partial"',
        'rm -rf -- "$partial/.work"',
        'rm -rf -- "${RAG_BACKUP_DIR:?}/$name"',
        "rm -rf -- \"$work\"' EXIT",
    }), deletes
    backup = _BACKUP.read_text(encoding="utf-8")
    assert '"$partial" == "$RAG_BACKUP_DIR"/*.partial' in backup
    assert '[[ "$name" =~ $BACKUP_NAME_RE ]] || die "refusing to delete $name"' in backup
    for word in ("docker volume rm", "docker system prune", "volume prune", "down -v", "DROP TABLE"):
        assert word not in _ALL_TEXT, word


# --- retention (runs the real script, no Docker) -------------------------------------


def _complete(root: Path, name: str) -> Path:
    d = root / name
    d.mkdir()
    (d / "manifest.json").write_text("{}")
    (d / "SHA256SUMS").write_text("")
    return d


def test_retention_keeps_the_newest_n_and_touches_nothing_else(tmp_path: Path) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep-me").write_text("x")
    names = [f"202610{day:02d}T030000Z" for day in range(1, 7)]
    for name in names:
        _complete(root, name)
    (root / "20261007T030000Z.partial").mkdir()             # an interrupted run
    (root / "20260930T030000Z").mkdir()                     # no SHA256SUMS: not complete
    (root / "operator-notes").mkdir()                       # not a backup name
    (root / "20260901T030000Z").symlink_to(outside)         # a symlink is never followed
    (root / "20260902T030000Z.tar").write_text("x")         # a file

    result = _run([_BASH, str(_BACKUP), "--prune-only", "--keep", "2"],
                  env={"RAG_BACKUP_DIR": str(root)}, check=True)

    left = sorted(p.name for p in root.iterdir())
    assert left == sorted(names[-2:] + ["20261007T030000Z.partial", "20260930T030000Z",
                                        "operator-notes", "20260901T030000Z", "20260902T030000Z.tar"])
    assert (outside / "keep-me").read_text() == "x"
    assert result.stderr.count("retention: deleted") == 4


@pytest.mark.parametrize("bad", ["0", "-1", "two", "10000"])
def test_retention_refuses_a_keep_that_could_delete_everything(tmp_path: Path, bad: str) -> None:
    _complete(tmp_path, "20261001T030000Z")
    result = _run([_BASH, str(_BACKUP), "--prune-only", "--keep", bad], env={"RAG_BACKUP_DIR": str(tmp_path)})
    assert result.returncode == 2
    assert (tmp_path / "20261001T030000Z").is_dir()


def test_the_backups_directory_must_be_a_real_directory(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    result = _run([_BASH, str(_BACKUP), "--prune-only"], env={"RAG_BACKUP_DIR": str(link)})
    assert result.returncode == 1 and "not a symlink" in result.stderr


# --- the dump parser and --verify-only (no Docker) --------------------------------------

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


def _verify(backup: Path) -> subprocess.CompletedProcess[str]:
    # No docker on PATH is needed for --verify-only: nothing is contacted.
    return _run([_BASH, str(_RESTORE), "--verify-only", str(backup)])


def test_verify_only_accepts_an_intact_backup(tmp_path: Path) -> None:
    result = _verify(_fake_backup(tmp_path))
    assert result.returncode == 0, result.stderr
    assert "the backup is intact" in result.stderr


def test_the_sums_file_is_sha256sum_compatible(tmp_path: Path) -> None:
    b = _fake_backup(tmp_path)
    for line in (b / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        assert hashlib.sha256((b / name).read_bytes()).hexdigest() == digest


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
    result = _verify(b)
    assert result.returncode == 1, result.stderr
    assert message in result.stderr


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


# --- RUNBOOK -------------------------------------------------------------------------


def test_the_runbook_runs_the_scripts_and_proposes_a_timer_it_does_not_enable() -> None:
    section = _RUNBOOK.split("## 5. ", 1)[1].split("\n## 6. ", 1)[0]
    assert "tools/production/backup.sh" in section and "tools/production/restore.sh" in section
    assert "restore.sh --verify-only" in section
    assert "OnCalendar=" in section and "rag-backup.timer" in section
    assert "User=ragsvc" in section
    # Proposed, not switched on by anything in this repository.
    assert "systemctl enable" not in "\n".join(
        p.read_text(encoding="utf-8") for p in (_BACKUP, _RESTORE, _LIB))


# --- live round trip (opt-in) ----------------------------------------------------------

_LIVE = os.environ.get("RAG_BACKUP_LIVE_E2E") == "1"
_SOURCE = "rag-backup-test"
_TARGET = "rag-backup-test-restore"

_SEED_SQL = r"""
CREATE TABLE rag_alembic_version (version_num VARCHAR(64) NOT NULL PRIMARY KEY);
INSERT INTO rag_alembic_version VALUES ('20261019_p4_round_trip');
CREATE TABLE library_items (
  id INT AUTO_INCREMENT PRIMARY KEY,
  title VARCHAR(200) NOT NULL,
  body TEXT NOT NULL,
  digest VARBINARY(16),
  uid UUID
) DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
INSERT INTO library_items (title, body, digest, uid)
SELECT CONCAT('كتاب ', seq),
       CONCAT('سطر أول\nINSERT INTO `library_items` VALUES (1);\n', 'quote '' and backslash \\ ', seq),
       UNHEX(MD5(seq)), UUID()
FROM seq_1_to_250;
CREATE TABLE empty_table (id INT PRIMARY KEY);
CREATE TABLE audit_log (id INT AUTO_INCREMENT PRIMARY KEY, item_id INT NOT NULL);
CREATE TRIGGER library_items_audit AFTER INSERT ON library_items
  FOR EACH ROW INSERT INTO audit_log (item_id) VALUES (NEW.id);
INSERT INTO library_items (title, body) VALUES ('after the trigger', 'x');
"""
_EXPECTED_ROWS = {"rag_alembic_version": 1, "library_items": 251, "empty_table": 0, "audit_log": 1}

_SEED_FILES = r"""
set -eu
mkdir -p /o/private/student-1 /o/academic/course-1 /r
printf '%%PDF-1.7 private\n' > /o/private/student-1/notes.pdf
printf 'محاضرة\n' > '/o/academic/course-1/محاضرة 1.pptx'
head -c 200000 /dev/urandom > /o/academic/course-1/scan.bin
: > /o/academic/course-1/empty.txt
chown -R 10001:10001 /o && chmod -R go-rwx /o
printf '{"run": 1}\n' > /r/report-1.json
chown -R 10001:10001 /r
"""


def _stack_env(tmp: Path, project: str) -> dict[str, str]:
    return {
        "RAG_COMPOSE_FILE": str(_FIXTURE),
        "RAG_ENV_FILE": str(tmp / "stack.env"),
        "RAG_COMPOSE_PROJECT": project,
        "RAG_ORIGINALS_VOLUME": f"{project}_library-originals",
        "RAG_LMS_REPORTS_VOLUME": f"{project}_lms-sync-reports",
        "RAG_ROOT": str(tmp / "root"),
        "RAG_BACKUP_DIR": str(tmp / "backups"),
    }


def _compose(env: dict[str, str], *args: str, **kw):
    return _run(["docker", "compose", "-p", env["RAG_COMPOSE_PROJECT"], "--env-file", env["RAG_ENV_FILE"],
                 "-f", env["RAG_COMPOSE_FILE"], *args], **kw)


def _lib(env: dict[str, str], code: str, *args: str, input: bytes | None = None, check: bool = True):
    return _run([_BASH, "-c", f'set -euo pipefail; source "{_LIB}"; QDRANT_RAW=$(mktemp); {code}', "lib", *args],
                env=env, input=input, check=check, timeout=600)


def _table_counts(env: dict[str, str]) -> dict[str, int]:
    sql = "\nUNION ALL\n".join(f"SELECT '{t}', COUNT(*) FROM `{t}`" for t in sorted(_EXPECTED_ROWS)) + ";\n"
    out = _lib(env, "mariadb_query", input=sql.encode()).stdout
    return {line.split("\t")[0]: int(line.split("\t")[1]) for line in out.splitlines() if line}


def _row_digest(env: dict[str, str]) -> str:
    sql = "SELECT id, title, body, HEX(digest), uid FROM library_items ORDER BY id;\n"
    return hashlib.sha256(_lib(env, "mariadb_query", input=sql.encode()).stdout.encode()).hexdigest()


def _points(env: dict[str, str], collection: str) -> int:
    return int(_lib(env, 'qdrant_count "$1"', collection).stdout.strip())


@pytest.mark.skipif(not _LIVE, reason="set RAG_BACKUP_LIVE_E2E=1 (needs Docker) for the real round trip")
def test_backup_and_restore_round_trip_on_two_disposable_stacks(tmp_path: Path) -> None:
    assert shutil.which("docker"), "docker is required"
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(mode=0o700)
    for name in ("mariadb-root-password", "mariadb-app-password"):
        p = secrets_dir / name
        p.write_text(secrets.token_urlsafe(32) + "\n")
        # Read by UID 999 inside the container; throw-away test values only.
        p.chmod(0o644)
    (secrets_dir / "qdrant.env").write_text(f"QDRANT__SERVICE__API_KEY={secrets.token_urlsafe(32)}\n")
    (secrets_dir / "qdrant.env").chmod(0o644)
    (tmp_path / "stack.env").write_text(f"RAG_SECRETS_DIR={secrets_dir}\n")
    (tmp_path / "backups").mkdir(mode=0o700)
    (tmp_path / "root").mkdir()
    source, target = _stack_env(tmp_path, _SOURCE), _stack_env(tmp_path, _TARGET)
    try:
        for env in (source, target):
            _compose(env, "--profile", "init", "up", "--no-deps", "volumes-init", check=True, timeout=300)
            _compose(env, "up", "-d", "--wait", "mariadb-rag", "qdrant", check=True, timeout=600)

        # ---- seed the source ------------------------------------------------
        _lib(source, "mariadb_query", input=_SEED_SQL.encode())
        assert _table_counts(source) == _EXPECTED_ROWS
        hybrid = {"vectors": {"dense": {"size": 4, "distance": "Cosine"}}, "sparse_vectors": {"sparse": {}}}
        _lib(source, 'qdrant_api PUT /collections/university_materials_hybrid_v1 "$1"', json.dumps(hybrid))
        _lib(source, 'qdrant_api PUT "/collections/university_materials_hybrid_v1/index?wait=true" "$1"',
             json.dumps({"field_name": "course_ref", "field_schema": "keyword"}))
        points = [{"id": i, "vector": {"dense": [1.0, i % 7 + 0.5, 0.25, i / 300],
                                       "sparse": {"indices": [i % 50, 50 + i % 13], "values": [0.5, 1.5]}},
                   "payload": {"course_ref": f"C{i % 9}", "title": f"محاضرة {i}"}} for i in range(1, 301)]
        _lib(source, 'qdrant_api PUT "/collections/university_materials_hybrid_v1/points?wait=true" "$1"',
             json.dumps({"points": points}))
        _lib(source, 'qdrant_api PUT /collections/small_dense "$1"',
             json.dumps({"vectors": {"size": 3, "distance": "Dot"}}))
        _lib(source, 'qdrant_api PUT "/collections/small_dense/points?wait=true" "$1"',
             json.dumps({"points": [{"id": i, "vector": [i, 1, 0]} for i in range(1, 8)]}))
        assert _points(source, "university_materials_hybrid_v1") == 300
        _run(["docker", "run", "--rm", "--network", "none",
              "-v", f"{source['RAG_ORIGINALS_VOLUME']}:/o", "-v", f"{source['RAG_LMS_REPORTS_VOLUME']}:/r",
              _lib_value("RAG_HELPER_IMAGE"), "sh", "-c", _SEED_FILES], check=True)

        # ---- back up (with a writer that --stop-writers pauses) -------------
        _compose(source, "up", "-d", "api", check=True, timeout=120)
        result = _run([_BASH, str(_BACKUP), "--keep", "3", "--min-free-mb", "100", "--stop-writers"],
                      env=source, timeout=900)
        assert result.returncode == 0, result.stderr
        assert "stopping the writers for a mutually consistent backup: api" in result.stderr
        running = _compose(source, "ps", "--status", "running", "--services", check=True).stdout.split()
        assert "api" in running                                         # started again
        backup = Path(result.stdout.strip().splitlines()[-1])
        assert backup.parent == tmp_path / "backups" and re.fullmatch(r"\d{8}T\d{6}Z", backup.name)
        assert oct(backup.stat().st_mode & 0o777) == "0o700"
        manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["mariadb"]["tables"] == _EXPECTED_ROWS
        assert manifest["mariadb"]["alembic_heads"] == ["20261019_p4_round_trip"]
        assert {c: v["points"] for c, v in manifest["qdrant"]["collections"].items()} == {
            "university_materials_hybrid_v1": 300, "small_dense": 7}
        assert manifest["volumes"]["library-originals"]["files"] == 4
        assert manifest["volumes"]["lms-sync-reports"]["files"] == 1
        # No snapshot is left behind in the source Qdrant.
        listing = _lib(source, 'qdrant_api GET /collections/university_materials_hybrid_v1/snapshots').stdout
        assert json.loads(listing)["result"] == []
        # The operator's own tool agrees with the seal.
        tool = ["sha256sum", "-c", "SHA256SUMS"] if shutil.which("sha256sum") else ["shasum", "-a", "256", "-c", "SHA256SUMS"]
        check = subprocess.run(tool, cwd=backup, capture_output=True)
        assert check.returncode == 0, check.stdout

        assert manifest["writers_stopped"] is True

        # ---- restore refuses while a writer runs, and writes nothing ---------
        _compose(target, "up", "-d", "api", check=True, timeout=120)
        refused = _run([_BASH, str(_RESTORE), str(backup)], env=target, timeout=300)
        assert refused.returncode == 1 and "stop the writers first" in refused.stderr
        empty = "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE();\n"
        assert _lib(target, "mariadb_query", input=empty.encode()).stdout.strip() == "0"
        _compose(target, "stop", "api", check=True, timeout=120)

        # ---- restore into the empty second stack ------------------------------
        result = _run([_BASH, str(_RESTORE), str(backup)], env=target, timeout=900)
        assert result.returncode == 0, result.stderr
        assert "restore complete and verified by content markers" in result.stderr

        # Independent of the script's own checks: the content is the source's.
        assert _table_counts(target) == _table_counts(source) == _EXPECTED_ROWS
        assert _row_digest(target) == _row_digest(source)
        trigger = "SELECT COUNT(*) FROM information_schema.triggers WHERE trigger_schema = DATABASE();\n"
        assert _lib(target, "mariadb_query", input=trigger.encode()).stdout.strip() == "1"
        for c, n in (("university_materials_hybrid_v1", 300), ("small_dense", 7)):
            assert _points(target, c) == _points(source, c) == n
        search = json.dumps({"vector": {"name": "dense", "vector": [1.0, 2.5, 0.25, 0.1]}, "limit": 3,
                             "filter": {"must": [{"key": "course_ref", "match": {"value": "C3"}}]},
                             "with_payload": True})
        hits = [json.loads(_lib(env, 'qdrant_api POST /collections/university_materials_hybrid_v1/points/search "$1"',
                                search).stdout)["result"] for env in (source, target)]
        assert [h["id"] for h in hits[0]] == [h["id"] for h in hits[1]] and hits[0]
        for key in ("RAG_ORIGINALS_VOLUME", "RAG_LMS_REPORTS_VOLUME"):
            owners = _run(["docker", "run", "--rm", "--network", "none", "-v", f"{target[key]}:/v:ro",
                           _lib_value("RAG_HELPER_IMAGE"), "sh", "-c", "find /v -mindepth 1 -exec stat -c %u {} + | sort -u"],
                          check=True).stdout.split()
            assert owners == ["10001"], (key, owners)

        # ---- a second restore into the now non-empty stack is refused --------
        again = _run([_BASH, str(_RESTORE), str(backup)], env=target, timeout=300)
        assert again.returncode == 1 and "nothing was written" in again.stderr
        assert _table_counts(target) == _EXPECTED_ROWS

        # ---- in-place rollback: --replace-database / --replace-collections ----
        _lib(target, "mariadb_query", input=b"CREATE TABLE stray (id INT); DELETE FROM library_items WHERE id < 11;\n")
        _lib(target, 'qdrant_api POST "/collections/small_dense/points/delete?wait=true" "$1"',
             json.dumps({"points": [1, 2, 3]}))
        assert _points(target, "small_dense") == 4
        replaced = _run([_BASH, str(_RESTORE), "--only", "mariadb,qdrant", "--replace-database",
                         "--replace-collections", str(backup)], env=target, timeout=900)
        assert replaced.returncode == 0, replaced.stderr
        assert _table_counts(target) == _EXPECTED_ROWS
        assert _row_digest(target) == _row_digest(source)
        tables = _lib(target, "mariadb_query", input=b"SHOW TABLES;\n").stdout.split()
        assert sorted(tables) == sorted(_EXPECTED_ROWS)            # `stray` is gone
        assert _points(target, "small_dense") == 7
    finally:
        for env in (source, target):
            _compose(env, "--profile", "init", "down", "-v", "--remove-orphans", timeout=300)
