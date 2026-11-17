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


def _pinned(image: str) -> str:
    """The reviewed pin of a compose image: ``${RAG_X_IMAGE:-<pin>}`` -> ``<pin>``.

    A release overrides it with its local alias in release.env (M13 P2); the
    pin is what the alias was proved against.
    """
    match = re.fullmatch(r"\$\{RAG_[A-Z]+_IMAGE:-([^}]+)\}", image)
    return match.group(1) if match else image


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
    # The writers are exactly the long-running services of the app image:
    # derived from compose.yml, so a new writing service fails here until
    # backup.sh and restore.sh know it.
    app_image = services["api"]["image"]
    derived = {
        name for name, svc in services.items()
        if svc.get("image") == app_image
        and (svc.get("restart", "no") != "no" or svc.get("profiles") == ["retirement"])
    }
    assert set(_lib_value("WRITER_SERVICES").split()) == derived
    assert derived >= {"api", "dispatcher", "library-worker", "retirement"}  # anti-vacuity
    assert set(_lib_value("INDEX_WRITER_SERVICES").split()) == {"library-worker", "retirement"}
    volumes = _COMPOSE["volumes"]
    assert _lib_value("RAG_ORIGINALS_VOLUME") == volumes["rag-library-originals"]["name"]
    assert _lib_value("RAG_LMS_REPORTS_VOLUME") == volumes["rag-lms-sync-reports"]["name"]
    assert _lib_value("RAG_MOBILE_IMAGES_VOLUME") == volumes["rag-mobile-images"]["name"]
    assert _lib_value("RAG_COMPOSE_PROJECT") == _COMPOSE["name"]
    assert _lib_value("RAG_HELPER_IMAGE") == _pinned(services["originals-init"]["image"])
    assert services["qdrant"]["environment"]["QDRANT__STORAGE__SNAPSHOTS_PATH"] == "/qdrant/snapshots"
    assert "rag-qdrant-snapshots:/qdrant/snapshots" in services["qdrant"]["volumes"]
    assert services["mariadb-rag"]["environment"]["MARIADB_ROOT_PASSWORD_FILE"] == "/run/secrets/mariadb_root_password"
    assert "MARIADB_DATABASE" in services["mariadb-rag"]["environment"]


def _sourced_lib(tmp_path: Path, script: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Source backup-lib.sh with a fake ``docker`` that prints its argv."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "docker"
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    fake.chmod(0o755)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("RAG_")}
    full = {**clean, "PATH": f"{bin_dir}{os.pathsep}{clean.get('PATH', '')}", **env}
    return subprocess.run([_BASH, "-c", f'set -Eeuo pipefail; source "{_LIB}"; {script}'],
                          env=full, capture_output=True, text=True, check=True)


def test_an_installed_release_supplies_its_image_tags_and_helper_alias(tmp_path: Path) -> None:
    # M13 P2 x P4: on the server the images come from `docker load`, which
    # cannot restore a digest reference, so the release's release.env (beside
    # its compose.yml) names local aliases.  The scripts must read it like
    # RUNBOOK `dcr` does, or `docker run` of the pinned alpine would reach for a
    # registry the server never uses.
    production = tmp_path / "current" / "infrastructure" / "production"
    production.mkdir(parents=True)
    (production / "compose.yml").write_text("services: {}\n", encoding="utf-8")
    alias = "localhost/rag-assistant-vendor/alpine:3.20-d9e853e87e55"
    (production / "release.env").write_text(
        f"RAG_APP_IMAGE=rag-assistant-app:2026.10.13-abcdef012345\nRAG_ALPINE_IMAGE={alias}\n", encoding="utf-8"
    )
    env = {"RAG_ROOT": str(tmp_path)}
    helper = _sourced_lib(tmp_path, 'printf "%s" "$RAG_HELPER_IMAGE"', env).stdout
    assert helper == alias
    argv = _sourced_lib(tmp_path, "dc ps", env).stdout.splitlines()
    files = [argv[i + 1] for i, a in enumerate(argv) if a == "--env-file"]
    assert files == [str(tmp_path / "config" / ".env.production"), str(production / "release.env")]
    # An explicit helper wins; without a release.env the reviewed pin is used.
    assert _sourced_lib(tmp_path, 'printf "%s" "$RAG_HELPER_IMAGE"',
                        {**env, "RAG_HELPER_IMAGE": "x:1"}).stdout == "x:1"
    (production / "release.env").unlink()
    assert _sourced_lib(tmp_path, 'printf "%s" "$RAG_HELPER_IMAGE"', env).stdout == _pinned(
        _COMPOSE["services"]["originals-init"]["image"]
    )
    argv = _sourced_lib(tmp_path, "dc ps", env).stdout.splitlines()
    assert argv.count("--env-file") == 1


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
        assert svc["image"] == _pinned(prod[name]["image"]), name
        assert "ports" not in svc, name
        assert svc["networks"] == ["backend"]
    assert fixture["networks"]["backend"]["internal"] is True
    assert fixture["services"]["volumes-init"]["network_mode"] == "none"
    for key in ("MARIADB_ROOT_PASSWORD_FILE", "MARIADB_DATABASE"):
        assert fixture["services"]["mariadb-rag"]["environment"][key] == prod["mariadb-rag"]["environment"][key]
    assert (fixture["services"]["qdrant"]["environment"]["QDRANT__STORAGE__SNAPSHOTS_PATH"]
            == prod["qdrant"]["environment"]["QDRANT__STORAGE__SNAPSHOTS_PATH"])
    assert fixture["services"]["qdrant"]["healthcheck"]["test"] == prod["qdrant"]["healthcheck"]["test"]
    # The same capabilities, so `exec` as root in the round trip proves what
    # production allows (reading the 0600 secret, writing /qdrant/snapshots).
    for name in ("mariadb-rag", "qdrant"):
        for key in ("security_opt", "cap_drop", "cap_add"):
            assert fixture["services"][name].get(key) == prod[name].get(key), (name, key)
    assert prod["mariadb-rag"]["cap_drop"] == ["ALL"] and prod["qdrant"]["cap_drop"] == ["ALL"]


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
        'rm -rf -- "${RAG_BACKUP_DIR:?}/$name"',      # retention, and a stale <ts>.partial
        'rm -rf -- "$work"',
        'rm -f -- "$lock/pid"',
        'rm -f -- "$lock_dir/pid"; rmdir -- "$lock_dir" 2>/dev/null || true; fi',
    }), deletes
    backup = _BACKUP.read_text(encoding="utf-8")
    assert '"$partial" == "$RAG_BACKUP_DIR"/*.partial' in backup
    assert '[[ "$name" =~ $BACKUP_NAME_RE ]] || die "refusing to delete $name"' in backup
    assert '[[ "$name" =~ $PARTIAL_NAME_RE && -d "$entry" && ! -L "$entry" ]] || continue' in backup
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
    (root / "20261007T030000Z.partial").mkdir()             # an interrupted run: stale under the lock
    (root / "20261008T030000Z.partial").symlink_to(outside) # a symlink is never followed
    (root / "x20261009T030000Z.partial").mkdir()            # not exactly a backup name
    (root / "20260930T030000Z").mkdir()                     # no SHA256SUMS: not complete
    (root / "operator-notes").mkdir()                       # not a backup name
    (root / "20260901T030000Z").symlink_to(outside)         # a symlink is never followed
    (root / "20260902T030000Z.tar").write_text("x")         # a file

    result = _run([_BASH, str(_BACKUP), "--prune-only", "--keep", "2"],
                  env={"RAG_BACKUP_DIR": str(root)}, check=True)

    left = sorted(p.name for p in root.iterdir() if p.name != ".backup.lock")
    assert left == sorted(names[-2:] + ["20261008T030000Z.partial", "x20261009T030000Z.partial",
                                        "20260930T030000Z", "operator-notes", "20260901T030000Z",
                                        "20260902T030000Z.tar"])
    assert (outside / "keep-me").read_text() == "x"
    assert result.stderr.count("retention: deleted") == 4
    assert "removed 20261007T030000Z.partial, left by an interrupted run" in result.stderr


def test_retention_never_deletes_a_labelled_backup(tmp_path: Path) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    names = [f"202610{day:02d}T030000Z" for day in range(1, 6)]
    for name in names:
        _complete(root, name)
    (root / names[0] / "KEEP").write_text("pre-upgrade\n")       # the oldest, made with --label
    _run([_BASH, str(_BACKUP), "--prune-only", "--keep", "2"], env={"RAG_BACKUP_DIR": str(root)}, check=True)
    left = sorted(p.name for p in root.iterdir() if p.name != ".backup.lock")
    assert left == [names[0], *names[-2:]]


def test_a_stale_lock_never_blocks_the_next_run(tmp_path: Path) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    lock = root / ".backup.lock"
    if shutil.which("flock"):
        lock.write_text("")                                  # a file left behind: flock is free
    else:
        lock.mkdir()                                         # the fallback: a dead owner's PID
        dead = subprocess.Popen(["true"])
        dead.wait()
        (lock / "pid").write_text(f"{dead.pid}\n")
    result = _run([_BASH, str(_BACKUP), "--prune-only"], env={"RAG_BACKUP_DIR": str(root)})
    assert result.returncode == 0, result.stderr


def test_a_live_lock_holder_is_respected(tmp_path: Path) -> None:
    root = tmp_path / "backups"
    root.mkdir()
    lock = root / ".backup.lock"
    if shutil.which("flock"):
        holder = subprocess.Popen(["flock", str(lock), "sleep", "30"])
    else:
        lock.mkdir()
        holder = subprocess.Popen(["sleep", "30"])
        (lock / "pid").write_text(f"{holder.pid}\n")
    try:
        import time
        time.sleep(0.5)
        result = _run([_BASH, str(_BACKUP), "--prune-only"], env={"RAG_BACKUP_DIR": str(root)})
        assert result.returncode == 1 and "another backup" in result.stderr
    finally:
        holder.kill()
        holder.wait()


@pytest.mark.parametrize("bad", ["", "Pre", "a b", "../x", "x" * 41])
def test_a_label_is_a_short_slug(tmp_path: Path, bad: str) -> None:
    result = _run([_BASH, str(_BACKUP), "--label", bad], env={"RAG_BACKUP_DIR": str(tmp_path)})
    assert result.returncode == 2, result.stderr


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


def _hardlink_tar(entries: list[tuple[str, str, str | bytes]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for kind, name, value in entries:
            item = tarfile.TarInfo(name)
            if kind == "file":
                item.size = len(value)
                tar.addfile(item, io.BytesIO(value))
            else:
                item.type, item.linkname = tarfile.LNKTYPE, value
                tar.addfile(item)
    return buf.getvalue()


def test_tar_listing_counts_hardlink_aliases_with_verified_content(tmp_path: Path) -> None:
    archive = tmp_path / "files.tar.gz"
    archive.write_bytes(_hardlink_tar([("file", "original", b"same"), ("link", "alias", "original"),
                                       ("link", "chain", "alias")]))
    listing = tmp_path / "listing"
    result = _helper("tar-listing", str(archive), str(listing))
    digest = hashlib.sha256(b"same").hexdigest()
    assert result.returncode == 0 and result.stdout.strip() == "3"
    assert listing.read_text().splitlines() == [f"{digest}  alias", f"{digest}  chain", f"{digest}  original"]


@pytest.mark.parametrize("duplicate", ["dir/./file", "dir//file"])
def test_restore_rejects_equivalent_archive_paths_before_writes(tmp_path: Path, duplicate: str) -> None:
    backup = _fake_backup(tmp_path)
    (backup / "volumes/library-originals.tar.gz").write_bytes(
        _hardlink_tar([("file", "dir/file", b"same"), ("file", duplicate, b"same")])
    )
    digest = hashlib.sha256(b"same").hexdigest()
    (backup / "volumes/library-originals.sha256").write_text(f"{digest}  dir/file\n{digest}  {duplicate}\n")
    _reseal(backup)
    env = _stubbed(tmp_path, running="mariadb-rag qdrant")
    result = _run([_BASH, str(_RESTORE), "--only", "volumes", str(backup)], env=env)
    assert result.returncode == 1 and "a path appears twice" in result.stderr
    log = Path(env["STUB_LOG"])
    assert not log.exists() or "volume-restore" not in log.read_text()


def test_tar_listing_normalizes_hardlink_target_without_rejecting_valid_paths(tmp_path: Path) -> None:
    archive = tmp_path / "files.tar.gz"
    archive.write_bytes(_hardlink_tar([("file", "./dir/file", b"same"), ("link", "dir/alias", "dir//./file")]))
    listing = tmp_path / "listing"
    result = _helper("tar-listing", str(archive), str(listing))
    digest = hashlib.sha256(b"same").hexdigest()
    assert result.returncode == 0 and result.stdout.strip() == "2"
    assert listing.read_text().splitlines() == [f"{digest}  dir/alias", f"{digest}  dir/file"]


@pytest.mark.parametrize("name", ["dir/../file", "/dir/file"])
def test_tar_listing_rejects_unsafe_raw_paths_before_normalizing(tmp_path: Path, name: str) -> None:
    archive = tmp_path / "files.tar.gz"
    archive.write_bytes(_hardlink_tar([("file", name, b"same")]))
    result = _helper("tar-listing", str(archive), str(tmp_path / "listing"))
    assert result.returncode == 1 and "unsafe path" in result.stderr


def test_restore_refuses_unlisted_hardlink_before_writing(tmp_path: Path) -> None:
    backup = _fake_backup(tmp_path)
    archive = backup / "volumes/library-originals.tar.gz"
    archive.write_bytes(_hardlink_tar([("file", "original", b"same"), ("link", "alias", "original")]))
    (backup / "volumes/library-originals.sha256").write_text(f"{hashlib.sha256(b'same').hexdigest()}  original\n")
    _reseal(backup)
    env = _stubbed(tmp_path, running="mariadb-rag qdrant")
    result = _run([_BASH, str(_RESTORE), "--only", "volumes", str(backup)], env=env)
    assert result.returncode == 1 and "file content markers differ" in result.stderr
    log = Path(env["STUB_LOG"])
    assert not log.exists() or "volume-restore" not in log.read_text()


@pytest.mark.parametrize("entries", [
    [("link", "alias", "missing")],
    [("link", "a", "b"), ("link", "b", "a")],
    [("file", "same", b"x"), ("link", "same", "same")],
    [("link", "alias", "original"), ("file", "original", b"x")],
])
def test_invalid_hardlinks_are_rejected_before_restore_writes(tmp_path: Path, entries) -> None:
    backup = _fake_backup(tmp_path)
    archive = backup / "volumes/library-originals.tar.gz"
    archive.write_bytes(_hardlink_tar(entries))
    _reseal(backup)
    env = _stubbed(tmp_path, running="mariadb-rag qdrant")
    result = _run([_BASH, str(_RESTORE), "--only", "volumes", str(backup)], env=env)
    assert result.returncode == 1
    log = Path(env["STUB_LOG"])
    assert not log.exists() or "volume-restore" not in log.read_text()


def test_restore_accepts_and_verifies_listed_hardlink_alias(tmp_path: Path) -> None:
    backup = _fake_backup(tmp_path)
    archive = backup / "volumes/library-originals.tar.gz"
    archive.write_bytes(_hardlink_tar([("file", "original", b"same"), ("link", "alias", "original")]))
    digest = hashlib.sha256(b"same").hexdigest()
    listing = f"{digest}  alias\n{digest}  original\n"
    (backup / "volumes/library-originals.sha256").write_text(listing)
    _reseal(backup)
    env = _stubbed(tmp_path, running="mariadb-rag qdrant")
    env.update(STUB_RESTORE_STATE=str(tmp_path / "restored"), STUB_LISTING=listing,
               RAG_ORIGINALS_VOLUME="synthetic-originals")
    result = _run([_BASH, str(_RESTORE), "--only", "volumes", str(backup)], env=env)
    assert result.returncode == 0, result.stderr
    assert "volume synthetic-originals verified: 2 files" in result.stderr
    assert _calls(env).count("volume-restore synthetic-originals:/dst") == 1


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
    assert "older backup does not include mobile images" in result.stderr


@pytest.mark.parametrize("present", [False, None])
def test_mobile_image_presence_is_explicit(tmp_path: Path, present: bool | None) -> None:
    backup = _fake_backup(tmp_path)
    path = backup / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["volumes"]["mobile-images"] = {"present": present}
    path.write_text(json.dumps(manifest))
    _reseal(backup)
    result = _verify(backup)
    if present is False:
        assert result.returncode == 0 and "mobile images volume was absent" in result.stderr
    else:
        assert result.returncode == 1 and "must declare" in result.stderr


@pytest.mark.parametrize("damage", ["hash", "escape", "symlink"])
def test_verify_refuses_damaged_mobile_image_archive(tmp_path: Path, damage: str) -> None:
    backup = _fake_backup(tmp_path)
    path = backup / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["volumes"]["mobile-images"] = {"present": True, "file": "volumes/mobile-images.tar.gz",
                                               "listing": "volumes/mobile-images.sha256", "files": 1}
    path.write_text(json.dumps(manifest))
    archive = backup / "volumes/mobile-images.tar.gz"
    listing = backup / "volumes/mobile-images.sha256"
    listing.write_text(f"{hashlib.sha256(b'image').hexdigest()}  image.png\n")
    if damage == "symlink":
        with tarfile.open(archive, "w:gz") as output:
            item = tarfile.TarInfo("image.png")
            item.type, item.linkname = tarfile.SYMTYPE, "elsewhere"
            output.addfile(item)
    else:
        archive.write_bytes(_tar_gz({"../outside" if damage == "escape" else "image.png": b"changed"}))
    _reseal(backup)
    result = _verify(backup)
    assert result.returncode == 1
    assert {"hash": "file content markers differ", "escape": "unsafe path", "symlink": "symlink"}[damage] in result.stderr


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
    assert message in result.stderr


@pytest.mark.parametrize("only", ["", ",", "mariadb,", ",qdrant", "mariadb,,volumes", "files", "MariaDB"])
def test_restore_refuses_an_only_that_names_no_part(tmp_path: Path, only: str) -> None:
    result = _run([_BASH, str(_RESTORE), "--only", only, str(_fake_backup(tmp_path))])
    assert result.returncode == 2, result.stderr
    assert "comma-separated list" in result.stderr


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


# --- the scripts' control flow against a scripted `docker` (no Docker) -----------------

# Answers exactly the calls backup.sh and restore.sh make, logs every one to
# $STUB_LOG, and fails where $STUB_FAIL says.  It proves ordering and clean-up,
# not Docker itself (the live round trip below does that).
_STUB = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
log = open(os.environ["STUB_LOG"], "a", encoding="utf-8")
fail = set(filter(None, os.environ.get("STUB_FAIL", "").split(",")))
def out(s):
    sys.stdout.write(s); sys.stdout.flush()
def http(status, body):
    out("HTTP/1.0 %d X\r\nContent-Type: application/json\r\n\r\n%s" % (status, json.dumps(body)))
if args[:2] == ["volume", "inspect"]:
    log.write("volume-inspect\n"); sys.exit(0 if os.environ.get("STUB_ARCHIVE") or os.environ.get("STUB_RESTORE_STATE") else 1)
if args[:1] == ["run"] and os.environ.get("STUB_RESTORE_STATE"):
    state = os.environ["STUB_RESTORE_STATE"]
    exists = os.path.exists(state)
    if "-xzf" in args:
        log.write("volume-restore " + args[args.index("-v") + 1] + "\n")
        open(state, "wb").write(sys.stdin.buffer.read()); sys.exit(0)
    if "-c" in args:
        script = args[args.index("-c") + 1]
        if "head -n 1" in script:
            out("/src/image.png\n" if exists else "")
        elif exists:
            out(os.environ["STUB_LISTING"])
        sys.exit(0)
if args[:1] == ["run"] and os.environ.get("STUB_ARCHIVE"):
    log.write("volume-copy\n"); log.flush()
    if "volume-copy" in fail: sys.exit(1)
    sys.stdout.buffer.write(open(os.environ["STUB_ARCHIVE"], "rb").read()); sys.exit(0)
if args[0] != "compose":
    log.write("unexpected %r\n" % args); sys.exit(9)
rest = args[args.index("-f") + 2:]
profile = rest[:2] == ["--profile", "retirement"]
if profile:
    rest = rest[2:]
if rest[:1] == ["ps"]:
    running = os.environ.get("STUB_RUNNING", "").split()
    out("\n".join(s for s in running if profile or s != "retirement") + "\n"); sys.exit(0)
if rest[:1] in (["stop"], ["start"]):
    log.write("%s %s\n" % (rest[0], " ".join(rest[1:])))
    sys.exit(1 if rest[0] in fail else 0)
if rest[:2] == ["exec", "-T"]:
    service, script, extra = rest[2], rest[5] if len(rest) > 5 else "", rest[6:]
    if service == "mariadb-rag":
        stdin = sys.stdin.read() if "mariadb-dump" not in script else ""
        if "mariadb-dump" in script:
            log.write("mariadb-dump\n")
            out("CREATE TABLE `t` (\n  `id` int\n);\nINSERT INTO `t` VALUES (1);\n-- Dump completed on x\n")
        elif "SELECT DATABASE()" in stdin:
            out("rag_assistant\n")
        elif "information_schema.tables" in stdin and "COUNT(*)" in stdin:
            out("0\n")
        else:
            log.write("mariadb-load\n")
            sys.exit(1 if "mariadb-load" in fail else 0)
        sys.exit(0)
    if service == "qdrant" and rest[4] == "-c" and extra[:1] == ["qdrant-http"]:
        method, path = extra[1], extra[2]
        log.write("qdrant %s %s\n" % (method, path))
        if method == "GET" and path == "/collections":
            http(200, {"result": {"collections": [{"name": "c1"}]}})
        elif path.endswith("/points/count"):
            http(200, {"result": {"count": 5}})
        elif method == "POST" and path.startswith("/collections/c1/snapshots"):
            http(200, {"result": {"name": "c1-1.snapshot"}})
        elif method == "DELETE":
            http(200, {"result": True})
        elif method == "GET":
            http(404, {"status": {"error": "not found"}})
        else:
            http(500, {})
        sys.exit(0)
    if service == "qdrant" and extra[:1] == ["read-snapshot"]:
        log.write("read-snapshot %s\n" % extra[1])
        if "read-snapshot" in fail:
            sys.exit(1)
        out("snapshot-bytes"); sys.exit(0)
log.write("unexpected %r\n" % rest)
sys.exit(9)
"""


def _stubbed(tmp_path: Path, *, running: str, fail: str = "") -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    stub = bin_dir / "docker"
    stub.write_text(_STUB)
    stub.chmod(0o755)
    (tmp_path / "backups").mkdir(mode=0o700)
    (tmp_path / "compose.yml").write_text("services: {}\n")
    return {
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "STUB_LOG": str(tmp_path / "docker.log"), "STUB_RUNNING": running, "STUB_FAIL": fail,
        "RAG_BACKUP_DIR": str(tmp_path / "backups"), "RAG_COMPOSE_FILE": str(tmp_path / "compose.yml"),
        "RAG_ENV_FILE": "", "RAG_ROOT": str(tmp_path / "root"),
    }


def _calls(env: dict[str, str]) -> list[str]:
    return Path(env["STUB_LOG"]).read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("writers", ["library-worker", "retirement", "library-worker retirement", ""])
def test_a_daily_backup_pauses_the_index_writer_for_the_dump_and_the_snapshots(tmp_path: Path, writers: str) -> None:
    env = _stubbed(tmp_path, running=f"mariadb-rag qdrant api dispatcher {writers}")
    result = _run([_BASH, str(_BACKUP), "--min-free-mb", "0", "--label", "pre-upgrade"], env=env)
    assert result.returncode == 0, result.stderr
    calls = _calls(env)
    lifecycle = [c for c in calls if c.startswith(("stop", "start"))]
    assert lifecycle == ([f"stop {writers}", f"start {writers}"] if writers else [])
    if writers:
        stop, start = calls.index(f"stop {writers}"), calls.index(f"start {writers}")
        assert stop < calls.index("mariadb-dump") < calls.index("read-snapshot c1") < start
        assert calls.index("qdrant DELETE /collections/c1/snapshots/c1-1.snapshot?wait=true") < start
        assert all(i < start for i, call in enumerate(calls) if call == "volume-inspect")
    backup = Path(result.stdout.strip().splitlines()[-1])
    manifest = json.loads((backup / "manifest.json").read_text())
    assert manifest["consistency"] == "index-writer-paused" and manifest["writers_stopped"] is False
    assert manifest["volumes"]["mobile-images"]["present"] is False
    assert manifest["label"] == "pre-upgrade" and (backup / "KEEP").read_text() == "pre-upgrade\n"
    assert manifest["qdrant"]["collections"]["c1"]["points"] == 5
    assert _verify(backup).returncode == 0                     # KEEP is sealed with the rest


def test_a_stop_that_fails_half_way_still_restarts_every_writer(tmp_path: Path) -> None:
    env = _stubbed(tmp_path, running="mariadb-rag qdrant api dispatcher library-worker retirement", fail="stop")
    result = _run([_BASH, str(_BACKUP), "--min-free-mb", "0", "--stop-writers"], env=env)
    assert result.returncode == 1
    assert _calls(env) == ["stop api dispatcher library-worker retirement", "start api dispatcher library-worker retirement"]
    assert [p.name for p in (tmp_path / "backups").iterdir() if p.name != ".backup.lock"] == []


@pytest.mark.parametrize("failure", [False, True])
def test_retirement_stays_paused_during_volume_copy_and_resumes_on_failure(tmp_path: Path, failure: bool) -> None:
    env = _stubbed(tmp_path, running="mariadb-rag qdrant retirement", fail="volume-copy" if failure else "")
    archive = tmp_path / "volume.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        data = b"synthetic original"
        item = tarfile.TarInfo("original.txt")
        item.size = len(data)
        output.addfile(item, io.BytesIO(data))
    env["STUB_ARCHIVE"] = str(archive)
    result = _run([_BASH, str(_BACKUP), "--min-free-mb", "0"], env=env)
    assert result.returncode == (1 if failure else 0), result.stderr
    calls = _calls(env)
    assert calls.index("stop retirement") < calls.index("mariadb-dump") < calls.index("volume-copy")
    assert calls.index("volume-copy") < calls.index("start retirement")
    assert [c for c in calls if c.startswith(("stop", "start"))] == ["stop retirement", "start retirement"]
    if failure:
        assert [p.name for p in (tmp_path / "backups").iterdir() if p.name != ".backup.lock"] == []
    else:
        backup = Path(result.stdout.strip().splitlines()[-1])
        assert json.loads((backup / "manifest.json").read_text())["volumes"]["library-originals"]["files"] == 1
        assert json.loads((backup / "manifest.json").read_text())["volumes"]["mobile-images"]["files"] == 1


def test_a_failed_backup_deletes_its_snapshot_from_qdrant(tmp_path: Path) -> None:
    env = _stubbed(tmp_path, running="mariadb-rag qdrant library-worker retirement", fail="read-snapshot")
    result = _run([_BASH, str(_BACKUP), "--min-free-mb", "0"], env=env)
    assert result.returncode == 1
    calls = _calls(env)
    assert calls[calls.index("read-snapshot c1") + 1:] == [
        "start library-worker retirement",
        "qdrant DELETE /collections/c1/snapshots/c1-1.snapshot?wait=true",
    ]
    assert [p.name for p in (tmp_path / "backups").iterdir() if p.name != ".backup.lock"] == []


def test_restore_refuses_running_retirement_before_writes(tmp_path: Path) -> None:
    backup = _fake_backup(tmp_path)
    env = _stubbed(tmp_path, running="mariadb-rag qdrant retirement")
    result = _run([_BASH, str(_RESTORE), "--only", "mariadb,qdrant", str(backup)], env=env)
    assert result.returncode == 1 and "stop the writers first" in result.stderr
    assert "retirement" in result.stderr and not any(c == "mariadb-load" or c.startswith("qdrant ") for c in _calls(env))


def test_mobile_images_restore_is_verified_idempotent_and_refuses_other_files(tmp_path: Path) -> None:
    backup = _fake_backup(tmp_path)
    manifest_path = backup / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["volumes"]["library-originals"]["present"] = False
    data = b"synthetic image"
    (backup / "volumes/mobile-images.tar.gz").write_bytes(_tar_gz({"image.png": data}))
    listing = f"{hashlib.sha256(data).hexdigest()}  image.png\n"
    (backup / "volumes/mobile-images.sha256").write_text(listing)
    manifest["volumes"]["mobile-images"] = {"present": True, "file": "volumes/mobile-images.tar.gz",
                                               "listing": "volumes/mobile-images.sha256", "files": 1}
    manifest_path.write_text(json.dumps(manifest))
    _reseal(backup)
    env = _stubbed(tmp_path, running="mariadb-rag qdrant")
    env.update(STUB_RESTORE_STATE=str(tmp_path / "restored"), STUB_LISTING=listing,
               RAG_MOBILE_IMAGES_VOLUME="synthetic-mobile-images")
    cmd = [_BASH, str(_RESTORE), "--only", "volumes", str(backup)]
    restored = _run(cmd, env=env)
    assert restored.returncode == 0, restored.stderr
    restore_call = "volume-restore synthetic-mobile-images:/dst"
    assert _calls(env).count(restore_call) == 1
    again = _run(cmd, env=env)
    assert again.returncode == 0 and "already held exactly" in again.stderr
    assert _calls(env).count(restore_call) == 1
    env["STUB_LISTING"] = f"{'0' * 64}  image.png\n"
    refused = _run(cmd, env=env)
    assert refused.returncode == 1 and "nothing was written" in refused.stderr
    assert _calls(env).count(restore_call) == 1


def test_old_backup_restores_without_claiming_mobile_image_coverage(tmp_path: Path) -> None:
    backup = _fake_backup(tmp_path)
    path = backup / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["volumes"]["library-originals"]["present"] = False
    path.write_text(json.dumps(manifest))
    _reseal(backup)
    env = _stubbed(tmp_path, running="mariadb-rag qdrant")
    result = _run([_BASH, str(_RESTORE), "--only", "volumes", str(backup)], env=env)
    assert result.returncode == 0, result.stderr
    assert "older backup does not include mobile images" in result.stderr
    assert not any(call.startswith("volume-restore") for call in _calls(env))


def test_a_restore_that_stops_half_way_prints_the_command_that_finishes_it(tmp_path: Path) -> None:
    backup = _fake_backup(tmp_path)
    env = _stubbed(tmp_path, running="mariadb-rag qdrant", fail="mariadb-load")
    result = _run([_BASH, str(_RESTORE), "--only", "mariadb,qdrant", str(backup)], env=env)
    assert result.returncode == 1
    assert "stopped while writing mariadb; restored and verified so far: nothing" in result.stderr
    assert f"--only mariadb,qdrant --replace-database --replace-collections {backup}" in result.stderr
    # A refusal before anything is written prints no resume command.
    env2 = _stubbed(tmp_path / "w", running="mariadb-rag qdrant api")
    refused = _run([_BASH, str(_RESTORE), str(backup)], env=env2)
    assert refused.returncode == 1 and "nothing was written" in refused.stderr
    assert "To finish" not in refused.stderr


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


def _section(start: str, end: str) -> str:
    return _RUNBOOK.split(start, 1)[1].split(end, 1)[0]


def test_the_runbook_keeps_every_pre_upgrade_backup_and_watches_the_timer() -> None:
    for start, end in (("### 2.6 ", "\n### 2.7 "), ("## 4. ", "\n## 5. ")):
        assert "backup.sh --stop-writers --label pre-upgrade" in _section(start, end), start
    section = _section("## 5. ", "\n## 6. ")
    assert "systemctl --failed" in section and "journalctl -u rag-backup.service" in section
    assert "OnFailure=" in section
    # The I/O settings are documented as host-only, not as protection.
    assert "مش بيتحدّ بيهم" in section


def test_the_runbook_reconciles_with_the_lms_before_students_see_a_restore() -> None:
    section = _section("## 5. ", "\n## 6. ")
    restore = section.index("restore.sh /opt/rag-assistant/backups/<ts>\n```")
    heads = section.index('["mariadb"]["alembic_heads"]', restore)
    migrate = section.index("dc --profile migrate run --rm migrate", heads)
    worker = section.index("dc up -d library-worker", migrate)
    sync = section.index("tools.lms_sync run --yes", worker)
    status = section.index("tools.lms_sync status", sync)
    opened = section.index("`library_gate_ready && dc up -d` (§2.7", status)
    assert restore < heads < migrate < worker < sync < status < opened
    assert "created_at" in section                                   # private deletions after it come back
    assert "--only qdrant,volumes --replace-collections" in section  # finishing a half restore
    rollback = _section("## 6. ", "\n## 7. ")
    assert "المزامنة مع الـLMS" in rollback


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
  FOR EACH ROW
INSERT INTO audit_log (item_id) VALUES (NEW.id);
INSERT INTO library_items (title, body) VALUES ('after the trigger', 'x');
CREATE TABLE generated_cols (id INT PRIMARY KEY, a INT NOT NULL, doubled INT AS (a * 2) VIRTUAL);
INSERT INTO generated_cols (id, a) VALUES (1, 1), (2, 2), (3, 3);
"""
# generated_cols makes mariadb-dump write `INSERT INTO `t` (`id`, `a`) VALUES`,
# and the trigger body keeps a line that starts with INSERT inside DELIMITER ;;.
_EXPECTED_ROWS = {"rag_alembic_version": 1, "library_items": 251, "empty_table": 0, "audit_log": 1,
                  "generated_cols": 3}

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
printf 'synthetic image\n' > /i/image.png
chown -R 10001:10001 /i && chmod -R go-rwx /i
"""


def _stack_env(tmp: Path, project: str) -> dict[str, str]:
    return {
        "RAG_COMPOSE_FILE": str(_FIXTURE),
        "RAG_ENV_FILE": str(tmp / "stack.env"),
        "RAG_COMPOSE_PROJECT": project,
        "RAG_ORIGINALS_VOLUME": f"{project}_library-originals",
        "RAG_LMS_REPORTS_VOLUME": f"{project}_lms-sync-reports",
        "RAG_MOBILE_IMAGES_VOLUME": f"{project}_mobile-images",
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
        # Production is 0600 and owned by 999; here the owner is the test
        # user, so 0600 is exactly what this host's Docker can still read
        # (RAG_BACKUP_SECRET_MODE=0644 for a Docker that cannot).
        p.chmod(int(os.environ.get("RAG_BACKUP_SECRET_MODE", "0600"), 8))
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
              "-v", f"{source['RAG_MOBILE_IMAGES_VOLUME']}:/i",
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
        assert manifest["volumes"]["mobile-images"]["files"] == 1
        # No snapshot is left behind in the source Qdrant.
        listing = _lib(source, 'qdrant_api GET /collections/university_materials_hybrid_v1/snapshots').stdout
        assert json.loads(listing)["result"] == []
        # The operator's own tool agrees with the seal.
        tool = ["sha256sum", "-c", "SHA256SUMS"] if shutil.which("sha256sum") else ["shasum", "-a", "256", "-c", "SHA256SUMS"]
        check = subprocess.run(tool, cwd=backup, capture_output=True)
        assert check.returncode == 0, check.stdout

        assert manifest["writers_stopped"] is True
        assert manifest["consistency"] == "all-writers-stopped"

        # ---- the daily form: only the index writer is paused ------------------
        _compose(source, "up", "-d", "library-worker", check=True, timeout=120)
        daily = _run([_BASH, str(_BACKUP), "--keep", "3", "--min-free-mb", "100", "--label", "pre-upgrade"],
                     env=source, timeout=900)
        assert daily.returncode == 0, daily.stderr
        assert "pausing Qdrant writers for the dump, snapshots and volumes: library-worker" in daily.stderr
        running = _compose(source, "ps", "--status", "running", "--services", check=True).stdout.split()
        assert {"api", "library-worker"} <= set(running)               # both running again
        daily_dir = Path(daily.stdout.strip().splitlines()[-1])
        daily_manifest = json.loads((daily_dir / "manifest.json").read_text(encoding="utf-8"))
        assert daily_manifest["consistency"] == "index-writer-paused"
        assert daily_manifest["mariadb"]["tables"] == _EXPECTED_ROWS
        assert (daily_dir / "KEEP").is_file()
        assert _run([_BASH, str(_RESTORE), "--verify-only", str(daily_dir)]).returncode == 0
        _compose(source, "stop", "library-worker", check=True, timeout=120)

        # ---- restore refuses while a writer runs, and writes nothing ---------
        _compose(target, "up", "-d", "api", check=True, timeout=120)
        refused = _run([_BASH, str(_RESTORE), str(backup)], env=target, timeout=300)
        assert refused.returncode == 1 and "stop the writers first" in refused.stderr
        empty = "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = DATABASE();\n"
        assert _lib(target, "mariadb_query", input=empty.encode()).stdout.strip() == "0"
        _compose(target, "stop", "api", check=True, timeout=120)

        # ---- a restore that stops half way, then is finished ----------------
        # A copy whose manifest is wrong about one collection: MariaDB is
        # restored, the first collection's count check fails.
        broken = tmp_path / "broken" / backup.name
        shutil.copytree(backup, broken)
        m = json.loads((broken / "manifest.json").read_text(encoding="utf-8"))
        m["qdrant"]["collections"]["small_dense"]["points"] = 999
        (broken / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        assert _helper("write-sums", str(broken)).returncode == 0
        half = _run([_BASH, str(_RESTORE), str(broken)], env=target, timeout=900)
        assert half.returncode == 1
        assert "stopped while writing qdrant; restored and verified so far: mariadb" in half.stderr
        assert f"--only qdrant,volumes --replace-collections {broken}" in half.stderr
        assert _table_counts(target) == _EXPECTED_ROWS

        # ---- finish into the half-restored second stack ------------------------
        result = _run([_BASH, str(_RESTORE), "--only", "qdrant,volumes", "--replace-collections", str(backup)],
                      env=target, timeout=900)
        assert result.returncode == 0, result.stderr
        assert "restore complete and verified by content markers" in result.stderr
        # Resuming again skips the volumes that already hold exactly these files.
        again_volumes = _run([_BASH, str(_RESTORE), "--only", "volumes", str(backup)], env=target, timeout=300)
        assert again_volumes.returncode == 0, again_volumes.stderr
        assert again_volumes.stderr.count("skipped: it already held exactly the backup's files") == 3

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
        for key in ("RAG_ORIGINALS_VOLUME", "RAG_LMS_REPORTS_VOLUME", "RAG_MOBILE_IMAGES_VOLUME"):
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


@pytest.mark.parametrize("target", ["/run/secrets/private", "private/u1/a.pdf", "missing-target", "../../outside"])
def test_symlinks_are_refused_even_with_a_valid_manifest_before_docker(tmp_path: Path, target: str) -> None:
    backup = _fake_backup(tmp_path)
    archive = backup / "volumes" / "library-originals.tar.gz"
    with tarfile.open(archive, "r:gz") as source:
        regular = [(member, source.extractfile(member).read()) for member in source]
    with tarfile.open(archive, "w:gz") as dest:
        for member, data in regular:
            dest.addfile(member, io.BytesIO(data))
        link = tarfile.TarInfo("./link")
        link.type = tarfile.SYMTYPE
        link.linkname = target
        dest.addfile(link)
    _reseal(backup)
    result = _verify(backup)
    assert result.returncode != 0 and "symlink in volume archive" in result.stderr
    # Restore must reject the sealed archive before calling any target command.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "docker-called"
    docker = bin_dir / "docker"
    docker.write_text('#!/bin/sh\n: > "$DOCKER_CALL_MARKER"\nexit 99\n', encoding="utf-8")
    docker.chmod(0o755)
    result = _run([_BASH, str(_RESTORE), str(backup)], env={
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "DOCKER_CALL_MARKER": str(marker),
    })
    assert result.returncode != 0 and "symlink in volume archive" in result.stderr
    assert not marker.exists()
