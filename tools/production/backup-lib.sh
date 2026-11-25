# shellcheck shell=bash
# Shared by tools/production/backup.sh and tools/production/restore.sh (M13 P4).
# Sourced, never executed.  RUNBOOK: infrastructure/production/RUNBOOK.md §5.
#
# Rules this file exists to keep in one place:
#   * every docker command names our Compose project only (`dc`), or a
#     throw-away helper container with no network and one named volume;
#   * no password or API key ever appears in a command line: MariaDB reads a
#     0600 option file written *inside* its container from the Compose secret,
#     and Qdrant calls are made inside the qdrant container, which already has
#     QDRANT__SERVICE__API_KEY in its environment;
#   * checks are by content markers (row counts, point counts, per-file
#     SHA-256), never by size.
#
# Every setting has the production default and can be pointed at another
# stack (the local round-trip test uses that).

RAG_ROOT=${RAG_ROOT:-/opt/rag-assistant}
RAG_BACKUP_DIR=${RAG_BACKUP_DIR:-$RAG_ROOT/backups}
RAG_COMPOSE_FILE=${RAG_COMPOSE_FILE:-$RAG_ROOT/current/infrastructure/production/compose.yml}
RAG_ENV_FILE=${RAG_ENV_FILE-$RAG_ROOT/config/.env.production}
# The installed release's own image tags (install_release.sh writes it beside
# compose.yml, RUNBOOK.md §2.2).  Read after RAG_ENV_FILE, like RUNBOOK `dcr`,
# so compose sees the same images the running stack was started with.
RAG_RELEASE_ENV=${RAG_RELEASE_ENV-$(dirname "$RAG_COMPOSE_FILE")/release.env}
RAG_COMPOSE_PROJECT=${RAG_COMPOSE_PROJECT:-rag-assistant}
RAG_ORIGINALS_VOLUME=${RAG_ORIGINALS_VOLUME:-rag-assistant-library-originals}
RAG_LMS_REPORTS_VOLUME=${RAG_LMS_REPORTS_VOLUME:-rag-assistant-lms-sync-reports}
RAG_MOBILE_IMAGES_VOLUME=${RAG_MOBILE_IMAGES_VOLUME:-rag-assistant-mobile-images}
RAG_QDRANT_TIMEOUT_SECONDS=${RAG_QDRANT_TIMEOUT_SECONDS:-120}
[[ "$RAG_QDRANT_TIMEOUT_SECONDS" =~ ^[1-9][0-9]{0,3}$ ]] && (( RAG_QDRANT_TIMEOUT_SECONDS <= 3600 )) || { echo "invalid RAG_QDRANT_TIMEOUT_SECONDS" >&2; exit 2; }
# The same alpine the production compose file uses for its one-shots.  On the
# server that is the release's local alias (RAG_ALPINE_IMAGE in release.env):
# `docker load` cannot restore the digest reference and the server never pulls.
if [[ -z "${RAG_HELPER_IMAGE:-}" && -n "$RAG_RELEASE_ENV" && -f "$RAG_RELEASE_ENV" ]]; then
  RAG_HELPER_IMAGE=$(grep -m1 '^RAG_ALPINE_IMAGE=' "$RAG_RELEASE_ENV" | cut -d= -f2- || true)
fi
RAG_HELPER_IMAGE=${RAG_HELPER_IMAGE:-alpine:3.20@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc}

readonly BACKUP_FORMAT="rag-assistant-backup/1"
readonly MARIADB_SERVICE="mariadb-rag"
readonly QDRANT_SERVICE="qdrant"
# The services that write to MariaDB, Qdrant or the originals volume: every
# long-running service of the app image (the test derives this set from
# compose.yml and compares it by equality).
readonly WRITER_SERVICES="api dispatcher raven-inbox library-worker"
# The only writer of Qdrant (index, re-index, withdraw).  backup.sh always
# pauses it around the dump and the snapshots, so the two stores describe the
# same moment even when the api and the dispatcher keep running.
readonly INDEX_WRITER_SERVICE="library-worker"
# alembic/env.py VERSION_TABLE.
readonly ALEMBIC_VERSION_TABLE="rag_alembic_version"
readonly BACKUP_NAME_RE='^[0-9]{8}T[0-9]{6}Z$'
# No '.': the manifest helpers address collections as qdrant.collections.<name>.
readonly COLLECTION_NAME_RE='^[A-Za-z0-9_-]{1,200}$'
readonly PARTIAL_NAME_RE='^[0-9]{8}T[0-9]{6}Z[.]partial$'

log() { printf '[%s] %s\n' "$(date -u +%H:%M:%SZ)" "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

require_commands() {
  local c
  for c in "$@"; do
    command -v "$c" >/dev/null 2>&1 || die "missing command: $c"
  done
}

dc() {
  local args=(-p "$RAG_COMPOSE_PROJECT" --project-directory "$(dirname "$RAG_COMPOSE_FILE")")
  if [[ -n "$RAG_ENV_FILE" ]]; then args+=(--env-file "$RAG_ENV_FILE"); fi
  if [[ -n "$RAG_RELEASE_ENV" && -f "$RAG_RELEASE_ENV" ]]; then args+=(--env-file "$RAG_RELEASE_ENV"); fi
  docker compose "${args[@]}" -f "$RAG_COMPOSE_FILE" "$@"
}

dc_timed() {
  local args=(-p "$RAG_COMPOSE_PROJECT" --project-directory "$(dirname "$RAG_COMPOSE_FILE")")
  if [[ -n "$RAG_ENV_FILE" ]]; then args+=(--env-file "$RAG_ENV_FILE"); fi
  if [[ -n "$RAG_RELEASE_ENV" && -f "$RAG_RELEASE_ENV" ]]; then args+=(--env-file "$RAG_RELEASE_ENV"); fi
  python3 -c 'import subprocess, sys
try:
    result = subprocess.run(sys.argv[2:], timeout=int(sys.argv[1]))
except subprocess.TimeoutExpired:
    sys.exit(124)
sys.exit(result.returncode)' "$RAG_QDRANT_TIMEOUT_SECONDS" docker compose "${args[@]}" -f "$RAG_COMPOSE_FILE" "$@"
}

running_services() { dc ps --status running --services; }

running_writers() {
  local running s out=""
  running=$(running_services) || die "cannot list the running services of $RAG_COMPOSE_PROJECT"
  for s in $WRITER_SERVICES; do
    if grep -qx -- "$s" <<<"$running"; then out+="$s "; fi
  done
  printf '%s' "${out% }"
}

require_running() {
  local running s
  running=$(running_services) || die "cannot list the running services of $RAG_COMPOSE_PROJECT"
  for s in "$@"; do
    grep -qx -- "$s" <<<"$running" || die "service $s is not running in project $RAG_COMPOSE_PROJECT"
  done
}

# ---------------------------------------------------------------------------
# MariaDB: scripts run by `sh` inside the mariadb-rag container.
# The prelude writes the root password from the Compose secret into a 0600
# option file in a private temporary directory and removes it on exit.  The
# password is read by `cat` (argv: the file name) and written by the shell's
# own printf builtin, so it never appears in any process's arguments.
# ---------------------------------------------------------------------------
read -r -d '' MARIADB_PRELUDE <<'SH' || true
set -eu
umask 077
d=$(mktemp -d)
trap 'rm -rf "$d"' EXIT
trap 'exit 130' HUP INT TERM
pw=$(cat /run/secrets/mariadb_root_password)
case "$pw" in
  ''|*[!A-Za-z0-9_.~+/=-]*) echo "the root password file is empty or has a character the option file cannot carry" >&2; exit 3 ;;
esac
printf '[client]\nuser=root\npassword="%s"\n' "$pw" > "$d/client.cnf"
pw=
test -n "${MARIADB_DATABASE:-}" || { echo "MARIADB_DATABASE is not set in the container" >&2; exit 3; }
SH

# SQL on stdin, tab-separated rows on stdout, in our database only.
read -r -d '' MARIADB_QUERY_SCRIPT <<'SH' || true
mariadb --defaults-extra-file="$d/client.cnf" --batch --skip-column-names \
  --default-character-set=utf8mb4 "$MARIADB_DATABASE"
SH

# A consistent dump of our database only (no CREATE DATABASE / USE, so it
# restores into the target stack's own MARIADB_DATABASE).  One INSERT per row,
# so the manifest's row counts are counted from the dump itself: they describe
# exactly the snapshot that was taken, even while the API keeps writing.
read -r -d '' MARIADB_DUMP_SCRIPT <<'SH' || true
mariadb-dump --defaults-extra-file="$d/client.cnf" --single-transaction --quick \
  --routines --triggers --events --skip-extended-insert --no-autocommit --hex-blob \
  --default-character-set=utf8mb4 "$MARIADB_DATABASE"
SH

# Drops and re-creates our database only (restore --replace-database).  The
# application user's grants are database-level rows in mysql.db and survive.
read -r -d '' MARIADB_RECREATE_SCRIPT <<'SH' || true
printf 'DROP DATABASE IF EXISTS `%s`;\nCREATE DATABASE `%s` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;\n' \
  "$MARIADB_DATABASE" "$MARIADB_DATABASE" \
  | mariadb --defaults-extra-file="$d/client.cnf" --batch
SH

mariadb_run() { # SCRIPT_VARIABLE_CONTENT; stdin and stdout pass through
  dc exec -T "$MARIADB_SERVICE" sh -c "$MARIADB_PRELUDE
$1"
}

mariadb_query() { mariadb_run "$MARIADB_QUERY_SCRIPT"; }

# ---------------------------------------------------------------------------
# Qdrant: one HTTP/1.0 request made by bash inside the qdrant container
# (the image has no curl).  The API key is that container's own environment
# variable, expanded by the printf builtin, so it is in no command line and
# never reaches this host.  The raw response goes to stdout.
# ---------------------------------------------------------------------------
read -r -d '' QDRANT_HTTP_SCRIPT <<'SH' || true
set -euo pipefail
export LC_ALL=C
method=$1 path=$2 body=${3-} deadline=$4
parent=$$
(
  sleep "$deadline" & timer=$!
  trap 'kill "$timer" 2>/dev/null || true; wait "$timer" 2>/dev/null || true; exit' TERM INT
  wait "$timer" || exit 0
  kill -TERM "$parent" 2>/dev/null || true
) >/dev/null 2>&1 & watchdog=$!
reader=""
cleanup_http() {
  [ -z "$reader" ] || { kill "$reader" 2>/dev/null || true; wait "$reader" 2>/dev/null || true; }
  kill "$watchdog" 2>/dev/null || true
  wait "$watchdog" 2>/dev/null || true
}
trap cleanup_http EXIT
trap 'exit 124' TERM INT HUP
exec 3<>/dev/tcp/127.0.0.1/6333
{
  printf '%s %s HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n' "$method" "$path"
  if [ -n "${QDRANT__SERVICE__API_KEY-}" ]; then printf 'api-key: %s\r\n' "$QDRANT__SERVICE__API_KEY"; fi
  printf 'Content-Type: application/json\r\nContent-Length: %s\r\n\r\n%s' "${#body}" "$body"
} >&3
cat <&3 & reader=$!
wait "$reader"
reader=""
SH

read -r -d '' QDRANT_SNAPSHOT_DIR_SCRIPT <<'SH' || true
d=${QDRANT__STORAGE__SNAPSHOTS_PATH:-/qdrant/snapshots}
case "$d" in /*) ;; *) d=/qdrant/${d#./} ;; esac
SH

# Streams one snapshot file of the qdrant container to stdout.
read -r -d '' QDRANT_READ_SNAPSHOT_SCRIPT <<SH || true
set -eu
$QDRANT_SNAPSHOT_DIR_SCRIPT
exec cat -- "\$d/\$1/\$2"
SH

# Stores stdin as <snapshots>/rag-restore/<collection>.snapshot and prints
# the absolute path.
read -r -d '' QDRANT_WRITE_SNAPSHOT_SCRIPT <<SH || true
set -eu
umask 077
$QDRANT_SNAPSHOT_DIR_SCRIPT
mkdir -p "\$d/rag-restore"
cat > "\$d/rag-restore/\$1.snapshot"
printf '%s\n' "\$d/rag-restore/\$1.snapshot"
SH

read -r -d '' QDRANT_REMOVE_RESTORE_SNAPSHOT_SCRIPT <<SH || true
set -eu
$QDRANT_SNAPSHOT_DIR_SCRIPT
rm -f -- "\$d/rag-restore/\$1.snapshot"
rmdir -- "\$d/rag-restore" 2>/dev/null || true
SH

qdrant_raw() { # METHOD PATH [BODY] -> raw HTTP response into the file named by $QDRANT_RAW
  dc_timed exec -T "$QDRANT_SERVICE" bash -c "$QDRANT_HTTP_SCRIPT" qdrant-http "$1" "$2" "${3-}" "$RAG_QDRANT_TIMEOUT_SECONDS" > "$QDRANT_RAW"
}

qdrant_api() { # METHOD PATH [BODY] -> JSON body of a 2xx response, or die
  qdrant_raw "$@" || die "qdrant request failed: $1 $2"
  py http-body "$QDRANT_RAW" || die "qdrant answered an error to: $1 $2"
}

qdrant_status() { # METHOD PATH [BODY] -> HTTP status code only
  qdrant_raw "$@" || die "qdrant request failed: $1 $2"
  py http-status "$QDRANT_RAW"
}

qdrant_count() { # COLLECTION -> exact point count
  qdrant_api POST "/collections/$1/points/count" '{"exact":true}' | py json-get result.count
}

# ---------------------------------------------------------------------------
# Volumes: a helper container with no network and the one named volume.
# ---------------------------------------------------------------------------
volume_exists() { docker volume inspect "$1" >/dev/null 2>&1; }

# Python is supplied by the already-installed application image, never pulled.
RAG_BACKUP_PYTHON_IMAGE=${RAG_BACKUP_PYTHON_IMAGE:-${RAG_APP_IMAGE:-}}
if [[ -z "$RAG_BACKUP_PYTHON_IMAGE" && -f "$RAG_RELEASE_ENV" ]]; then
  RAG_BACKUP_PYTHON_IMAGE=$(grep -m1 '^RAG_APP_IMAGE=' "$RAG_RELEASE_ENV" | cut -d= -f2- || true)
fi
read -r -d '' MOBILE_TIMESTAMPS_SCRIPT <<'PYCODE' || true
import json, os, stat, sys
operation, root = sys.argv[1:]
files = {}
for base, dirs, names in os.walk(root, followlinks=False):
    for name in dirs + names:
        path = os.path.join(base, name)
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise ValueError("unsupported mobile image entry")
        if stat.S_ISREG(info.st_mode):
            files[os.path.relpath(path, root)] = info.st_mtime_ns
if operation == "read":
    json.dump(files, sys.stdout, sort_keys=True)
elif operation == "write":
    expected = json.load(sys.stdin)
    if not isinstance(expected, dict) or set(expected) != set(files) or any(type(v) is not int or v < 0 for v in expected.values()):
        raise ValueError("mobile image timestamps do not match files")
    for name, ns in expected.items():
        path = os.path.join(root, name)
        current = os.stat(path, follow_symlinks=False)
        os.utime(path, ns=(current.st_atime_ns, ns), follow_symlinks=False)
else:
    raise ValueError("invalid operation")
PYCODE
mobile_timestamps() {
  local mode=$1 volume=$2 access=ro
  [[ "$mode" != write ]] || access=rw
  [[ -n "$RAG_BACKUP_PYTHON_IMAGE" ]] || die "RAG_BACKUP_PYTHON_IMAGE or release RAG_APP_IMAGE required for mobile images"
  docker run --rm -i --network none --pull never --entrypoint python -v "$volume":/src:"$access" \
    "$RAG_BACKUP_PYTHON_IMAGE" -c "$MOBILE_TIMESTAMPS_SCRIPT" "$mode" /src
}

volume_tar_to_stdout() {
  docker run --rm --network none -v "$1":/src:ro "$RAG_HELPER_IMAGE" tar -C /src -czf - .
}

volume_untar_from_stdin() {
  docker run --rm -i --network none -v "$1":/dst "$RAG_HELPER_IMAGE" tar -C /dst -xzf -
}

volume_listing() { # VOLUME -> "<sha256>  <./path>" for every regular file
  docker run --rm --network none -v "$1":/src:ro "$RAG_HELPER_IMAGE" \
    sh -c 'cd /src && find . -type f -exec sha256sum {} +'
}

volume_has_regular_files() {
  local first
  first=$(docker run --rm --network none -v "$1":/src:ro "$RAG_HELPER_IMAGE" \
    sh -c 'find /src -type f | head -n 1') || die "cannot inspect volume $1"
  [[ -n "$first" ]]
}

# ---------------------------------------------------------------------------
# Host-side helper: python3 (stock on Ubuntu 24.04), standard library only,
# compatible with Python 3.8+.  Subcommands are listed in main().
# ---------------------------------------------------------------------------
read -r -d '' PY_HELPER <<'PY' || true
import gzip, hashlib, json, os, re, sys, tarfile

def fail(msg):
    sys.stderr.write("ERROR: %s\n" % msg)
    sys.exit(1)

def split_http(path):
    data = open(path, "rb").read()
    head, sep, body = data.partition(b"\r\n\r\n")
    if not sep:
        fail("truncated HTTP response")
    status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
    m = re.match(r"HTTP/1\.[01] (\d{3})", status_line)
    if not m:
        fail("not an HTTP response")
    return int(m.group(1)), body

def http_status(path):
    print(split_http(path)[0])

def http_body(path):
    status, body = split_http(path)
    if not 200 <= status < 300:
        sys.stderr.write("HTTP %d: %s\n" % (status, body[:500].decode("utf-8", "replace")))
        sys.exit(1)
    sys.stdout.write(body.decode("utf-8"))

def dig(value, dotted):
    for part in dotted.split(".") if dotted else []:
        if isinstance(value, list):
            value = value[int(part)]
        else:
            value = value[part]
    return value

def json_get(dotted):
    value = dig(json.load(sys.stdin), dotted)
    print(value if isinstance(value, str) else json.dumps(value, sort_keys=True))

def collection_names():
    for c in json.load(sys.stdin)["result"]["collections"]:
        print(c["name"])

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()

# mariadb-dump writes `INSERT INTO `t` VALUES (...)`, or, for a table with a
# generated or invisible column, `INSERT INTO `t` (`a`, `b`) VALUES (...)`.
_IDENT = rb"`(?:[^`]|``)+`"
INSERT_RE = re.compile(rb"^INSERT INTO `((?:[^`]|``)+)`(?: \(" + _IDENT + rb"(?:, ?" + _IDENT + rb")*\))? VALUES ")
CREATE_RE = re.compile(rb"^CREATE TABLE `((?:[^`]|``)+)` \(")
def dump_summary(path, version_table):
    """Row counts per table, counted from the dump: with
    --skip-extended-insert every row is one INSERT line, and mariadb-dump
    escapes newlines inside values, so a line can only start a statement.
    Trigger and routine bodies (between `DELIMITER ;;` and `DELIMITER ;`) keep
    their own line breaks and are skipped; any other line that starts with
    INSERT and is not a row statement this parser knows fails the backup
    rather than counting zero rows."""
    alembic_re = re.compile(rb"^INSERT INTO `" + re.escape(version_table.encode("ascii"))
                            + rb"`(?: \(`version_num`\))? VALUES \('([^'\\]+)'\);$")
    tables, counts, heads, last = [], {}, [], b""
    in_body = False
    with gzip.open(path, "rb") as f:
        for line in f:
            line = line.rstrip(b"\n")
            if line.strip():
                last = line
            if line.startswith(b"DELIMITER "):
                in_body = line.strip() != b"DELIMITER ;"
                continue
            if in_body:
                continue
            m = INSERT_RE.match(line)
            if m:
                name = m.group(1).replace(b"``", b"`").decode("utf-8")
                counts[name] = counts.get(name, 0) + 1
                a = alembic_re.match(line)
                if a:
                    heads.append(a.group(1).decode("ascii"))
                continue
            if line.lstrip().upper().startswith(b"INSERT"):
                fail("an INSERT statement this parser does not know: %r" % line[:80])
            m = CREATE_RE.match(line)
            if m:
                tables.append(m.group(1).replace(b"``", b"`").decode("utf-8"))
    if in_body:
        fail("the dump ends inside a DELIMITER block: it is truncated")
    if not last.startswith(b"-- Dump completed"):
        fail("the dump does not end with '-- Dump completed': it is truncated")
    unknown = sorted(set(counts) - set(tables))
    if unknown:
        fail("rows for tables the dump never creates: %s" % unknown)
    if len(tables) != len(set(tables)):
        fail("a table is created twice in the dump")
    json.dump({
        "tables": {t: counts.get(t, 0) for t in sorted(tables)},
        "alembic_heads": sorted(heads),
    }, sys.stdout, sort_keys=True)

def norm(name):
    while name.startswith("./"):
        name = name[2:]
    return name

def safe_member(name):
    """A relative path that stays inside the volume it is extracted into."""
    n = norm(name)
    return not (name.startswith("/") or n.startswith("/") or ".." in n.split("/"))

def tar_listing(path, out):
    """SHA-256 of every regular file in the archive, from the archive itself."""
    rows = []
    with tarfile.open(path, "r|gz") as tar:
        for member in tar:
            if not safe_member(member.name):
                fail("unsafe path in %s: %r" % (path, member.name))
            if member.issym():
                fail("symlink in volume archive: %s" % path)
            if member.islnk() and not safe_member(member.linkname):
                fail("unsafe hard link target in %s: %r" % (path, member.linkname))
            if member.isfile():
                h = hashlib.sha256()
                f = tar.extractfile(member)
                for block in iter(lambda: f.read(1 << 20), b""):
                    h.update(block)
                rows.append((norm(member.name), h.hexdigest()))
            elif not (member.isdir() or member.islnk()):
                fail("unsupported member type in %s: %s" % (path, member.name))
    names = [r[0] for r in rows]
    if len(names) != len(set(names)):
        fail("a path appears twice in %s" % path)
    with open(out, "w", encoding="utf-8") as f:
        for name, digest in sorted(rows):
            f.write("%s  %s\n" % (digest, name))
    print(len(rows))

def compare_tar_mtimes(expected, actual):
    def times(path):
        with tarfile.open(path, "r:gz") as tar:
            entries = [(norm(m.name), int(m.mtime)) for m in tar if m.isfile()]
        if len(entries) != len(dict(entries)):
            fail("duplicate image archive entry")
        return dict(entries)
    if times(expected) != times(actual):
        fail("mobile image expiration timestamps differ")

def read_listing(path):
    rows = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line:
                continue
            digest, sep, name = line.partition("  ")
            if not sep or not re.fullmatch(r"[0-9a-f]{64}", digest):
                fail("malformed listing line in %s" % path)
            rows[norm(name)] = digest
    return rows

def check_mobile_timestamps(path, listing):
    try:
        with open(path, encoding="utf-8") as f:
            timestamps = json.load(f)
        if not isinstance(timestamps, dict) or set(timestamps) != set(read_listing(listing)):
            fail("mobile timestamp files do not match archive")
        if any(type(value) is not int or value < 0 for value in timestamps.values()):
            fail("invalid mobile image timestamp")
    except (OSError, ValueError):
        fail("invalid mobile timestamp metadata")

def compare_listings(expected, actual):
    e, a = read_listing(expected), read_listing(actual)
    missing = sorted(set(e) - set(a))
    extra = sorted(set(a) - set(e))
    changed = sorted(n for n in set(e) & set(a) if e[n] != a[n])
    if missing or extra or changed:
        fail("file content markers differ: %d missing, %d unexpected, %d changed (first: %s)"
             % (len(missing), len(extra), len(changed), (missing + extra + changed)[:3]))
    print(len(e))

def regular_files(root):
    out = []
    for base, dirs, files in os.walk(root):
        dirs.sort()
        for name in files:
            full = os.path.join(base, name)
            if os.path.islink(full):
                fail("symlink inside the backup: %s" % full)
            out.append(os.path.relpath(full, root).replace(os.sep, "/"))
    return sorted(out)

def write_sums(root):
    names = [n for n in regular_files(root) if n != "SHA256SUMS"]
    with open(os.path.join(root, "SHA256SUMS"), "w", encoding="utf-8") as f:
        for n in names:
            f.write("%s  %s\n" % (sha256_file(os.path.join(root, n)), n))
    print(len(names))

def verify_sums(root):
    """Every listed file matches, and no file is unlisted."""
    path = os.path.join(root, "SHA256SUMS")
    if not os.path.isfile(path):
        fail("no SHA256SUMS in %s" % root)
    listed = read_listing(path)
    present = set(n for n in regular_files(root) if n != "SHA256SUMS")
    missing = sorted(set(listed) - present)
    unlisted = sorted(present - set(listed))
    if missing:
        fail("files listed in SHA256SUMS are missing: %s" % missing[:5])
    if unlisted:
        fail("files not listed in SHA256SUMS: %s" % unlisted[:5])
    bad = sorted(n for n in listed if sha256_file(os.path.join(root, n)) != listed[n])
    if bad:
        fail("checksum mismatch: %s" % bad[:5])
    print(len(listed))

def manifest_put(path, dotted, raw, kind):
    data = json.load(open(path, encoding="utf-8")) if os.path.exists(path) else {}
    value = json.loads(raw) if kind == "json" else raw
    node, parts = data, dotted.split(".")
    for part in parts[:-1]:
        node = node.setdefault(part, {})
    node[parts[-1]] = value
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)

def manifest_get(path, dotted):
    value = dig(json.load(open(path, encoding="utf-8")), dotted)
    print(value if isinstance(value, str) else json.dumps(value, sort_keys=True))

def manifest_keys(path, dotted):
    for key in sorted(dig(json.load(open(path, encoding="utf-8")), dotted)):
        print(key)

VOLUME_KEYS = ("library-originals", "lms-sync-reports", "mobile-images")

def check_manifest(path, fmt, collection_re):
    """The format is known, and every file the manifest names is the one fixed
    path backup.sh writes for it: nothing outside the backup directory."""
    data = json.load(open(path, encoding="utf-8"))
    if data.get("format") != fmt:
        fail("unknown backup format %r (this tool reads %r)" % (data.get("format"), fmt))
    for key in ("created_at", "mariadb", "qdrant", "volumes"):
        if key not in data:
            fail("manifest has no %r" % key)
    if data["mariadb"].get("file") != "mariadb.sql.gz":
        fail("manifest names an unexpected dump file: %r" % data["mariadb"].get("file"))
    for c, entry in sorted(data["qdrant"].get("collections", {}).items()):
        if not re.fullmatch(collection_re, c):
            fail("unexpected collection name in the manifest: %r" % c)
        if entry.get("file") != "qdrant/%s.snapshot" % c:
            fail("manifest names an unexpected snapshot file for %s: %r" % (c, entry.get("file")))
    for key, entry in sorted(data["volumes"].items()):
        if key not in VOLUME_KEYS:
            fail("unknown volume key in the manifest: %r" % key)
        if key == "mobile-images" and "timestamps" in entry and entry["timestamps"] != "volumes/mobile-images.mtime-ns.json":
            fail("unexpected mobile timestamp path")
        if entry.get("present") is True and (
                entry.get("file") != "volumes/%s.tar.gz" % key
                or entry.get("listing") != "volumes/%s.sha256" % key):
            fail("manifest names unexpected files for volume %s" % key)

def compare_tables(manifest, actual_tsv):
    """Row count of every table equals the manifest, and the table sets match."""
    expected = json.load(open(manifest, encoding="utf-8"))["mariadb"]["tables"]
    actual = {}
    with open(actual_tsv, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if line:
                name, count = line.rsplit("\t", 1)
                actual[name] = int(count)
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    diff = sorted(t for t in set(expected) & set(actual) if expected[t] != actual[t])
    if missing or extra or diff:
        fail("MariaDB content markers differ: missing tables %s, unexpected tables %s, row counts %s"
             % (missing, extra, ["%s: %d != %d" % (t, actual[t], expected[t]) for t in diff[:10]]))
    print("%d tables, %d rows" % (len(expected), sum(expected.values())))

def count_sql(manifest):
    """One statement counting every table the manifest names."""
    tables = sorted(json.load(open(manifest, encoding="utf-8"))["mariadb"]["tables"])
    if not tables:
        print("SELECT 1 FROM DUAL WHERE FALSE;")
        return
    q = lambda t: "`" + t.replace("`", "``") + "`"
    lit = lambda t: "'" + t.replace("\\", "\\\\").replace("'", "''") + "'"
    print("\nUNION ALL\n".join("SELECT %s, COUNT(*) FROM %s" % (lit(t), q(t)) for t in tables) + ";")

def main():
    cmd, args = sys.argv[1], sys.argv[2:]
    table = {
        "http-status": http_status, "http-body": http_body, "json-get": json_get,
        "collection-names": collection_names, "dump-summary": dump_summary,
        "tar-listing": tar_listing, "compare-listings": compare_listings,
        "check-mobile-timestamps": check_mobile_timestamps,
        "compare-tar-mtimes": compare_tar_mtimes,
        "write-sums": write_sums, "verify-sums": verify_sums,
        "sha256": lambda p: print(sha256_file(p)),
        "manifest-put": manifest_put, "manifest-get": manifest_get,
        "manifest-keys": manifest_keys, "check-manifest": check_manifest,
        "compare-tables": compare_tables, "count-sql": count_sql,
    }
    if cmd not in table:
        fail("unknown helper command %r" % cmd)
    table[cmd](*args)

main()
PY

py() { python3 -c "$PY_HELPER" "$@"; }
