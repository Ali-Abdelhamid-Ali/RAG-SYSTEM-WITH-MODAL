#!/usr/bin/env python3
"""Generate the production secrets on the university server itself (M13 P1).

Run it **on the server**, from the release checkout, as the service user, so no
secret ever leaves the machine that uses it (RUNBOOK.md §2.3):

    python3 /opt/rag-assistant/current/tools/production/prepare_secrets.py \\
        --site <RAG_FRAPPE_SITE> --api-host <name or IP the bench uses> \\
        --out-dir /opt/rag-assistant/secrets

It needs only the Python standard library and the ``openssl`` command line, so
the host's ``python3`` runs it; nothing is imported from ``scr``.

What it writes (every file 0600, every directory 0700):

* ``keyrings/``  the server's RFC 9421 keyrings, the same ``LAYOUT`` as the
  isolated generator (``infrastructure/raven_isolated/prepare_service_auth_keyrings.py``:
  same purposes, same file names), bound to ``--site`` with key ids
  ``<prefix>-<purpose>-v<n>``;
* ``files/``     what ``compose.yml`` reads as Compose secrets: the API aggregate
  ``api-runtime.json``, ``gateway-inbound.json``, both MariaDB passwords, the
  internal CA certificate and the API and gateway TLS pairs;
* ``app.env``, ``gateway.env``, ``qdrant.env``  the names of ``secrets.example/``;
* ``bench/``     what the bench needs and nothing else: the ``bridge-*.json``
  keyrings, ``site-config.json`` (the ``site_config`` values, tokens included)
  and, only when the API certificate comes from the internal CA, ``ca.crt``.
  Move it to the bench over a secure channel and delete it here (RUNBOOK §2.4);
  a later run derives it again from ``keyrings/``;
* ``ca/ca.key``  the internal CA key; move it offline after the first run;
* the Compose ``.env.production`` (``--env-file``), from ``.env.production.example``:
  addresses and names only, no secret.

Rules it keeps:

* it never prints a secret value: only file names, variable names and a status;
* it is idempotent: an existing secret is kept, and is replaced only when its
  group is named in ``--rotate``; values the operator must supply stay empty
  placeholders, and ``--final`` refuses (exit 3) while any of them is missing,
  or while a kept certificate expires within ``RENEW_WITHIN_DAYS``;
* it refuses (exit 2) a symlink, a group/other-accessible file or directory,
  inconsistent existing secrets, a different ``--site`` than the one the
  existing keyrings are bound to, or a changed database user or name;
* a refusal writes nothing: every change of a run is staged in memory
  (``Staging``) and written only once every check has passed.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Iterable, Sequence
from urllib.parse import urlsplit

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_PENDING = 3

# The isolated generator's layout, verbatim: each counterpart receives only
# the purpose keys it must sign or verify.  test_prepare_secrets.py pins this
# to infrastructure/raven_isolated/prepare_service_auth_keyrings.py.
LAYOUT: dict[str, tuple[str, ...]] = {
    "bridge-outbound.json": ("jobs", "chat-metadata"),
    "bridge-library.json": ("library", "library-admin"),
    "bridge-admin.json": ("admin",),
    "bridge-native-feedback.json": ("native-feedback",),
    "bridge-result.json": ("result-write",),
    "bridge-read.json": ("native-read",),
    "bridge-stream.json": ("stream-relay",),
    "api-inbound.json": ("jobs", "chat-metadata"),
    "api-library.json": ("library", "library-admin"),
    "api-admin.json": ("admin",),
    "api-native-feedback.json": ("native-feedback",),
    "api-result.json": ("result-write",),
    "api-read.json": ("native-read",),
    "api-stream.json": ("stream-relay",),
    "api-gateway.json": ("gateway",),
    "gateway-inbound.json": ("gateway",),
}
API_INPUTS = (
    "api-inbound.json", "api-library.json", "api-admin.json", "api-result.json", "api-read.json", "api-stream.json",
    "api-gateway.json", "api-native-feedback.json",
)
BENCH_KEYRINGS = tuple(name for name in LAYOUT if name.startswith("bridge-"))
SERVER_KEYRINGS = tuple(name for name in LAYOUT if not name.startswith("bridge-"))
# site_config key of each bench keyring (docs/env-contract.md §8).  The admin
# keyring is shipped but not configured: identity retirement is its own opt-in.
BENCH_KEYRING_CONFIG = {
    "bridge-outbound.json": "raven_service_auth_outbound_keyring_file",
    "bridge-library.json": "raven_service_auth_library_keyring_file",
    "bridge-native-feedback.json": "raven_service_auth_native_feedback_keyring_file",
    "bridge-result.json": "raven_service_auth_result_keyring_file",
    "bridge-read.json": "raven_service_auth_read_keyring_file",
    "bridge-stream.json": "raven_service_auth_stream_keyring_file",
}

# Names of secrets.example/*.env.example (pinned by the mirror test).
APP_ENV_NAMES = (
    "DATABASE_URL",
    "RAVEN_CHAT_SERVICE_TOKEN",
    "RAVEN_CHAT_CURSOR_SECRET",
    "RAVEN_BRIDGE_CALLBACK_TOKEN",
    "MODEL_GATEWAY_API_KEY",
    "RAVEN_LIBRARY_QDRANT_API_KEY",
    "RAVEN_LMS_SYNC_PRINCIPAL",
    "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD",
)
MODAL_NAMES = ("MODAL_PROXY_TOKEN", "MEDMO_SERVER_URL", "BGE_SERVER_URL", "RERANKER_SERVER_URL", "HYBRID_BGE_SERVER_URL")
#: Plan 2026-11-10 (phase 3.2): the GPU app's scale control function.  Optional:
#: imported and rotated like the URLs above, never "pending" -- without it the
#: gateway leaves backlog scale-out off and everything else works.
MODAL_OPTIONAL_NAMES = ("GPU_SCALE_URL",)
GATEWAY_ENV_NAMES = ("GATEWAY_API_KEYS", *MODAL_NAMES)
QDRANT_ENV_NAMES = ("QDRANT__SERVICE__API_KEY",)

# .env.production: values this tool owns (derived from its arguments and the
# keyrings) and values only the operator can supply (empty until supplied).
# The Frappe values (2026-11-03, rest mode, no bridge): the site's HTTPS URL,
# the assistant (bot) user, the site time zone and the "<site>:<address>" the
# containers resolve the site to.
OPERATOR_KEYS = (
    "RAG_BGE_TOKENIZER_FILE", "RAG_APP_IMAGE", "RAG_GATEWAY_IMAGE", "RAG_API_BIND_IP",
    "RAG_FRAPPE_BASE_URL", "RAG_FRAPPE_ASSISTANT_USER", "RAG_FRAPPE_TIMEZONE", "RAG_FRAPPE_HOST_ENTRY",
)
#: The two Frappe API key pairs the university issues (one ``key:secret`` line each).
FRAPPE_KEY_FILES = ("frappe-assistant.key", "frappe-service.key")

ROTATABLE = (
    "service-auth",
    "chat-service-token",
    "callback-token",
    "cursor-secret",
    "gateway-api-key",
    "qdrant-api-key",
    "internal-ca",
    "api-tls",
    "gateway-tls",
    "modal",
)

# Rotations that change a file of bench/ (a keyring, a token, the CA it trusts).
BENCH_ROTATIONS = frozenset({"service-auth", "chat-service-token", "callback-token", "internal-ca", "api-tls"})

CA_DAYS = 1825
LEAF_DAYS = 397
RENEW_WITHIN_DAYS = 30
GATEWAY_HOST = "gateway"
MAX_GATEWAY_KEYS = 4

_PREFIX = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
_HOST_LABEL = re.compile(r"^(?!-)[A-Za-z0-9-]{1,63}(?<!-)$")
_DB_IDENTIFIER = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_RELEASE_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_LMS_PRINCIPAL = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}@service\.invalid$")
_LEGACY_LMS_PRINCIPAL = "rag-lms-sync@service.invalid"
_LMS_CONTROLLED_NAMES = ("RAVEN_LMS_SYNC_PRINCIPAL", "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD")


class Refusal(Exception):
    """A reason to stop.  The message never carries a secret value."""


def _now() -> int:
    return int(time.time())


def _token() -> str:
    # [A-Za-z0-9_-] only: safe in a URL, an env file and a JSON string.
    return secrets.token_urlsafe(48)


# ---------------------------------------------------------------------------
# Output: names and statuses only
# ---------------------------------------------------------------------------


class Report:
    """Status lines, held back until the run's writes are committed.

    A refused run therefore prints only its refusal, never a ``created`` or
    ``rotated`` line for a write that did not happen.
    """

    def __init__(self, out_dir: Path) -> None:
        self._out_dir = out_dir
        self.pending: list[str] = []
        self._held: list[str] | None = []

    def _emit(self, line: str) -> None:
        if self._held is None:
            print(line)
        else:
            self._held.append(line)

    def flush(self) -> None:
        for line in self._held or ():
            print(line)
        self._held = None

    def _name(self, path: Path) -> str:
        try:
            return str(path.relative_to(self._out_dir))
        except ValueError:
            return path.name

    def say(self, status: str, path: Path, name: str | None = None) -> None:
        label = self._name(path) + (f":{name}" if name else "")
        self._emit(f"{status} {label}")

    def pend(self, path: Path, name: str, why: str) -> None:
        label = f"{self._name(path)}:{name}"
        if label in self.pending:
            return
        self.pending.append(label)
        self._emit(f"pending {label} ({why})")


# ---------------------------------------------------------------------------
# Safe filesystem primitives
# ---------------------------------------------------------------------------


def _ensure_dir(path: Path) -> None:
    if path.is_symlink():
        raise Refusal(f"{path.name}: a symlink; refusing")
    if path.exists():
        metadata = path.lstat()
        if not stat.S_ISDIR(metadata.st_mode) or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise Refusal(f"{path.name}: not a 0700 directory; refusing")
        return
    path.mkdir(mode=0o700)
    os.chmod(path, 0o700)


def _check_file(path: Path) -> bool:
    """True when the file exists and is safe; False when it is absent."""

    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise Refusal(f"{path.name}: not a regular file with mode 0600 or stricter; refusing")
    return True


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except PermissionError as exc:
        raise Refusal(f"{path.name}: unreadable by this user; refusing") from exc
    except (OSError, UnicodeError) as exc:
        raise Refusal(f"{path.name}: unreadable; refusing") from exc


def _write_atomically(path: Path, data: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
        os.chmod(path, 0o600)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


class Staging:
    """Every write and removal of one run, held until nothing can refuse any more.

    Reads go through it, so a later step sees what an earlier step staged
    (the DATABASE_URL a new password file feeds, the CA a new leaf trusts).
    ``commit`` is the only place the tool writes a secret.
    """

    def __init__(self) -> None:
        self._writes: dict[Path, bytes] = {}
        self._removals: dict[Path, None] = {}
        self._dirs: dict[Path, None] = {}

    def exists(self, path: Path) -> bool:
        if path in self._writes:
            return True
        if path in self._removals:
            return False
        return _check_file(path)

    def read(self, path: Path) -> bytes:
        if path in self._writes:
            return self._writes[path]
        if path in self._removals or not _check_file(path):
            raise Refusal(f"{path.name}: missing; refusing")
        return _read_bytes(path)

    def write(self, path: Path, data: bytes) -> None:
        self._removals.pop(path, None)
        self._writes[path] = data

    def remove(self, path: Path) -> None:
        self._writes.pop(path, None)
        self._removals[path] = None

    def mkdir(self, path: Path) -> None:
        self._dirs[path] = None

    def commit(self) -> None:
        for directory in self._dirs:
            if not directory.exists():
                directory.mkdir(mode=0o700, parents=True)
        for path, data in self._writes.items():
            _write_atomically(path, data)
        for path in self._removals:
            if _check_file(path):
                path.unlink()


def _put(stage: Staging, path: Path, data: bytes, report: Report, *, status: str | None = None) -> bool:
    """Stage ``data`` unless the file already holds exactly it.  True on change."""

    exists = stage.exists(path)
    if exists and stage.read(path) == data:
        return False
    stage.write(path, data)
    report.say(status or ("updated" if exists else "created"), path)
    return True


# ---------------------------------------------------------------------------
# Env files (Compose env_file format: NAME=value, comments, blank lines)
# ---------------------------------------------------------------------------


class EnvFile:
    def __init__(self, path: Path, header: str = "") -> None:
        self.path = path
        self.exists = _check_file(path)
        self.lines: list[str] = _read_text(path).splitlines() if self.exists else header.splitlines()
        self._original = list(self.lines)

    def _index(self, name: str) -> int | None:
        for index, line in enumerate(self.lines):
            if line.partition("=")[0].strip() == name and not line.lstrip().startswith("#"):
                return index
        return None

    def get(self, name: str) -> str:
        index = self._index(name)
        return "" if index is None else self.lines[index].partition("=")[2].strip()

    def has(self, name: str) -> bool:
        return self._index(name) is not None

    def set(self, name: str, value: str) -> None:
        if "\n" in value or "\r" in value:
            raise Refusal(f"{name}: a value with a line break; refusing")
        index = self._index(name)
        line = f"{name}={value}"
        if index is None:
            self.lines.append(line)
        else:
            self.lines[index] = line

    def save(self, stage: Staging, report: Report) -> None:
        if self.exists and self.lines == self._original:
            return
        _put(stage, self.path, ("\n".join(self.lines) + "\n").encode("utf-8"), report)


def parse_env_values(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not _ENV_NAME.match(name):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values.setdefault(name, value)
    return values


# ---------------------------------------------------------------------------
# Service-auth keyrings
# ---------------------------------------------------------------------------


def _key_id(prefix: str, purpose: str, version: int) -> str:
    return f"{prefix}-{purpose}-v{version}"


def _record(prefix: str, purpose: str, version: int, site: str, secret: bytes) -> dict[str, object]:
    return {
        "key_id": _key_id(prefix, purpose, version),
        "purpose": purpose,
        "site": site,
        "secret": base64.b64encode(secret).decode("ascii"),
        "status": "active",
        "not_after": None,
    }


def _read_keyring(path: Path, *, site: str, purposes: tuple[str, ...]) -> list[dict[str, object]]:
    try:
        decoded = json.loads(_read_text(path))
    except json.JSONDecodeError as exc:
        raise Refusal(f"{path.name}: not a keyring; refusing") from exc
    if not isinstance(decoded, list) or not 1 <= len(decoded) <= 64:
        raise Refusal(f"{path.name}: not a keyring; refusing")
    seen_ids: set[str] = set()
    active: dict[str, int] = {}
    for record in decoded:
        if not isinstance(record, dict) or set(record) != {"key_id", "purpose", "site", "secret", "status", "not_after"}:
            raise Refusal(f"{path.name}: malformed keyring entry; refusing")
        key_id, purpose, secret = record["key_id"], record["purpose"], record["secret"]
        if not isinstance(key_id, str) or key_id in seen_ids or not isinstance(purpose, str) or not isinstance(secret, str):
            raise Refusal(f"{path.name}: malformed keyring entry; refusing")
        if record["site"] != site:
            raise Refusal(f"{path.name}: bound to another site than --site; refusing (a new site needs a new --out-dir)")
        if purpose not in purposes:
            raise Refusal(f"{path.name}: holds a purpose outside its layout; refusing")
        status, not_after = record["status"], record["not_after"]
        if status not in {"active", "retiring", "revoked"}:
            raise Refusal(f"{path.name}: malformed keyring entry; refusing")
        if not_after is not None and (isinstance(not_after, bool) or not isinstance(not_after, int)):
            raise Refusal(f"{path.name}: malformed keyring entry; refusing")
        if status == "retiring" and not_after is None:
            raise Refusal(f"{path.name}: malformed keyring entry; refusing")
        try:
            if len(base64.b64decode(secret, validate=True)) != 32:
                raise ValueError
        except (ValueError, binascii.Error) as exc:
            raise Refusal(f"{path.name}: malformed keyring entry; refusing") from exc
        seen_ids.add(key_id)
        if status == "active" and (not_after is None or not_after > _now()):
            active[purpose] = active.get(purpose, 0) + 1
    if set(active) != set(purposes) or any(count != 1 for count in active.values()):
        raise Refusal(f"{path.name}: needs exactly one active key per purpose; refusing")
    return decoded


def _canonical(records: Iterable[dict[str, object]]) -> list[str]:
    return sorted(json.dumps(record, sort_keys=True) for record in records)


def _next_version(prefix: str, purpose: str, records: list[dict[str, object]]) -> int:
    # Built from the actual prefix and purpose: a generic pattern cannot split
    # "prod-chat-metadata-v1" (both may contain "-").  The newest key is always
    # kept by a rotation (as retiring), so the versions only ever go up.
    own = re.compile(re.escape(prefix) + "-" + re.escape(purpose) + r"-v([1-9][0-9]{0,5})")
    versions = [0]
    for record in records:
        match = own.fullmatch(str(record["key_id"]))
        if match:
            versions.append(int(match.group(1)))
    taken = {str(record["key_id"]) for record in records}
    version = max(versions) + 1
    while _key_id(prefix, purpose, version) in taken:
        version += 1
    return version


def _rotated(records: list[dict[str, object]], *, prefix: str, purpose: str, site: str, grace: int) -> list[dict[str, object]]:
    now = _now()
    kept: list[dict[str, object]] = []
    for record in records:
        not_after = record["not_after"]
        if record["status"] == "revoked" or (isinstance(not_after, int) and not_after <= now):
            continue  # already unusable: rotation is the moment to drop it
        if record["status"] == "active":
            record = {**record, "status": "retiring", "not_after": now + grace}
        kept.append(record)
    version = _next_version(prefix, purpose, records)
    kept.append(_record(prefix, purpose, version, site, secrets.token_bytes(32)))
    return kept


def ensure_keyrings(
    out_dir: Path, *, site: str, prefix: str, rotate: bool, grace: int, stage: Staging, report: Report,
    write_bench: bool = True,
) -> tuple[str, str]:
    """Return active gateway and dedicated native feedback key IDs."""

    keyrings = out_dir / "keyrings"
    _ensure_dir(keyrings)
    if not any(_check_file(keyrings / name) for name in SERVER_KEYRINGS) and any(
        _check_file(out_dir / "files" / name) for name in ("api-runtime.json", "gateway-inbound.json")
    ):
        # Keyrings made another way: never replace them silently.
        raise Refusal("files/: holds keyrings this tool did not make (no keyrings/ sources); refusing")
    by_purpose: dict[str, list[dict[str, object]]] = {}
    for filename in SERVER_KEYRINGS:
        path = keyrings / filename
        if not _check_file(path):
            continue
        records = _read_keyring(path, site=site, purposes=LAYOUT[filename])
        for purpose in LAYOUT[filename]:
            mine = [record for record in records if record["purpose"] == purpose]
            known = by_purpose.setdefault(purpose, mine)
            if _canonical(known) != _canonical(mine):
                raise Refusal(f"{filename}: disagrees with another keyring on purpose {purpose}; refusing")

    # Each purpose once, although it appears in a bridge file and a server file.
    for purpose in dict.fromkeys(purpose for purposes in LAYOUT.values() for purpose in purposes):
        if purpose not in by_purpose:
            by_purpose[purpose] = [_record(prefix, purpose, 1, site, secrets.token_bytes(32))]
        elif rotate:
            by_purpose[purpose] = _rotated(by_purpose[purpose], prefix=prefix, purpose=purpose, site=site, grace=grace)

    def payload(records: list[dict[str, object]]) -> bytes:
        return (json.dumps(records, separators=(",", ":")) + "\n").encode("ascii")

    def records_for(filename: str) -> list[dict[str, object]]:
        return [record for purpose in LAYOUT[filename] for record in by_purpose[purpose]]

    files = out_dir / "files"
    aggregate = [record for filename in API_INPUTS for record in records_for(filename)]
    if len({str(record["key_id"]) for record in aggregate}) != len(aggregate) or len(aggregate) > 64:
        raise Refusal("api-runtime.json: key ids collide or exceed 64 entries; refusing")
    for filename in SERVER_KEYRINGS:
        _put(stage, keyrings / filename, payload(records_for(filename)), report)
    _put(stage, files / "api-runtime.json", payload(aggregate), report)
    _put(stage, files / "gateway-inbound.json", payload(records_for("gateway-inbound.json")), report)

    bench = out_dir / "bench"
    _ensure_dir(bench)
    for filename in BENCH_KEYRINGS if write_bench else ():
        _put(stage, bench / filename, payload(records_for(filename)), report)

    now = _now()
    (gateway_key,) = [
        record for record in by_purpose["gateway"]
        if record["status"] == "active" and (record["not_after"] is None or int(record["not_after"]) > now)
    ]
    (native_key,) = [record for record in by_purpose["native-feedback"]
                     if record["status"] == "active" and (record["not_after"] is None or int(record["not_after"]) > now)]
    return str(gateway_key["key_id"]), str(native_key["key_id"])


# ---------------------------------------------------------------------------
# TLS: an internal CA, the gateway's certificate and the API's
# ---------------------------------------------------------------------------


class OpenSSL:
    def __init__(self, binary: str, work: Path) -> None:
        self.binary = binary
        self.work = work

    def run(self, step: str, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        # Output is captured and never shown: openssl may echo file content.
        completed = subprocess.run(
            [self.binary, *arguments], capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
            env={**os.environ, "OPENSSL_CONF": str(self.work / "openssl.cnf")},
        )
        if check and completed.returncode != 0:
            raise Refusal(f"openssl failed at step '{step}'; nothing is shown, check the inputs")
        return completed

    def config(self, extensions: str) -> Path:
        path = self.work / "openssl.cnf"
        path.write_text(
            "[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = placeholder\n" + extensions,
            encoding="ascii",
        )
        os.chmod(path, 0o600)
        return path

    def new_key(self, path: Path) -> None:
        self.run("generate a P-256 key", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", str(path))
        os.chmod(path, 0o600)


def _san(host: str) -> str:
    try:
        return f"IP:{ipaddress.ip_address(host)}"
    except ValueError:
        return f"DNS:{host}"


def _permitted(host: str) -> str:
    """One nameConstraints subtree: exactly this IP, or this DNS name (and its subdomains)."""

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return f"permitted;DNS:{host}"
    network = ipaddress.ip_network(f"{address}/{address.max_prefixlen}")
    return f"permitted;IP:{address}/{network.netmask}"


def _new_ca(ssl: OpenSSL, ca_key: Path, ca_cert: Path, names: Sequence[str] = ()) -> None:
    """A self-signed CA; with ``names``, it can only vouch for those names.

    The bench may trust this CA for all its outbound HTTPS (RUNBOOK §2.4, O3),
    so a critical nameConstraints keeps a stolen ``ca.key`` from minting a
    certificate for any other host.
    """

    subtrees = [_permitted(name) for name in names]
    # A constraint binds only the name types it lists (RFC 5280 4.2.1.10):
    # without these, any IP address SAN would still be allowed.
    if names and not any(";IP:" in tree and ":" not in tree.split(";IP:")[1].split("/")[0] for tree in subtrees):
        subtrees.append("excluded;IP:0.0.0.0/0.0.0.0")
    if names and not any(";IP:" in tree and ":" in tree.split(";IP:")[1].split("/")[0] for tree in subtrees):
        subtrees.append("excluded;IP:::/::")
    constraints = f"nameConstraints = critical,{','.join(subtrees)}\n" if names else ""
    config = ssl.config(
        "[v3_ca]\nbasicConstraints = critical,CA:TRUE,pathlen:0\nkeyUsage = critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier = hash\n" + constraints
    )
    key = ssl.work / "ca.key"
    cert = ssl.work / "ca.crt"
    ssl.new_key(key)
    ssl.run(
        "self-sign the internal CA", "req", "-new", "-x509", "-key", str(key), "-days", str(CA_DAYS),
        "-subj", "/CN=rag-assistant internal CA", "-config", str(config), "-extensions", "v3_ca", "-out", str(cert),
    )
    _write_atomically(ca_key, key.read_bytes())
    _write_atomically(ca_cert, cert.read_bytes())


def _issue_leaf(ssl: OpenSSL, *, host: str, ca_key: Path, ca_cert: Path, key_out: Path, cert_out: Path) -> None:
    config = ssl.config(
        "[v3_leaf]\nbasicConstraints = critical,CA:FALSE\nkeyUsage = critical,digitalSignature\n"
        f"extendedKeyUsage = serverAuth\nsubjectAltName = {_san(host)}\n"
        "subjectKeyIdentifier = hash\nauthorityKeyIdentifier = keyid\n"
    )
    key = ssl.work / "leaf.key"
    csr = ssl.work / "leaf.csr"
    cert = ssl.work / "leaf.crt"
    ssl.new_key(key)
    # OpenSSL checks a host-like CN against a CA's DNS name constraints too, so
    # an IP host (whose constraint is an IP subtree) gets a neutral CN.
    try:
        ipaddress.ip_address(host)
        common_name = "rag-assistant"
    except ValueError:
        common_name = host if len(host) <= 64 else "rag-assistant"
    ssl.run("request a leaf certificate", "req", "-new", "-key", str(key), "-subj", f"/CN={common_name}", "-config", str(config), "-out", str(csr))
    # A positive 127-bit serial (RFC 5280: unique, at most 20 octets).
    serial = "0x" + format(int(secrets.token_hex(16), 16) >> 1 | 1 << 120, "x")
    ssl.run(
        "sign a leaf certificate", "x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key),
        "-set_serial", serial, "-days", str(LEAF_DAYS), "-extfile", str(config), "-extensions", "v3_leaf", "-out", str(cert),
    )
    _write_atomically(key_out, key.read_bytes())
    _write_atomically(cert_out, cert.read_bytes())
    for path in (key, csr, cert):
        path.unlink()


def _covers(ssl: OpenSSL, cert: Path, host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        flag = "-checkip"
    except ValueError:
        flag = "-checkhost"
    # openssl 3 exits non-zero on a mismatch; the verdict is read from stdout.
    completed = ssl.run("check the certificate name", "x509", "-in", str(cert), "-noout", flag, host, check=False)
    return completed.returncode == 0 and "does match" in completed.stdout and "NOT" not in completed.stdout


def _valid_for(ssl: OpenSSL, cert: Path, seconds: int) -> bool:
    return ssl.run(
        "check the certificate expiry", "x509", "-in", str(cert), "-noout", "-checkend", str(seconds), check=False
    ).returncode == 0


def _valid_for_a_day(ssl: OpenSSL, cert: Path) -> bool:
    return _valid_for(ssl, cert, 86400)


def _check_kept_expiry(ssl: OpenSSL, cert: Path, rotation: str, report: Report) -> None:
    """Refuse an expired kept certificate; mark one that expires soon as pending."""

    if not _valid_for_a_day(ssl, cert):
        raise Refusal(f"{cert.name}: expired or expires within a day; {rotation}")
    if not _valid_for(ssl, cert, RENEW_WITHIN_DAYS * 86400):
        report.pend(cert, "expiry", f"expires within {RENEW_WITHIN_DAYS} days; {rotation}")


def _pair_matches(ssl: OpenSSL, cert: Path, key: Path) -> bool:
    public_from_cert = ssl.run("read the certificate public key", "x509", "-in", str(cert), "-noout", "-pubkey").stdout
    public_from_key = ssl.run("read the private key's public half", "pkey", "-in", str(key), "-passin", "pass:", "-pubout").stdout
    return bool(public_from_cert.strip()) and public_from_cert.strip() == public_from_key.strip()


def _issued_by(ssl: OpenSSL, cert: Path, ca_cert: Path) -> bool:
    return ssl.run(
        "verify against the internal CA", "verify", "-CAfile", str(ca_cert), "-purpose", "sslserver", str(cert), check=False
    ).returncode == 0


def check_public_pair(ssl: OpenSSL, cert: Path, key: Path, host: str) -> None:
    for given in (cert, key):
        if not given.is_file():
            raise Refusal(f"{given.name}: not a readable file; refusing")
        if not os.access(given, os.R_OK):
            # Let's Encrypt keeps privkey.pem root-only: say so, instead of
            # letting openssl's failure read as "the key does not match".
            raise Refusal(
                f"{given.name}: unreadable by this user; copy it with sudo install -o ragsvc -m 0600 (RUNBOOK §2.3)"
            )
    if not _pair_matches(ssl, cert, key):
        raise Refusal("--api-cert/--api-key: the key does not match the certificate; refusing")
    if not _covers(ssl, cert, host):
        raise Refusal("--api-cert: does not cover --api-host; refusing")
    if not _valid_for_a_day(ssl, cert):
        raise Refusal("--api-cert: expired or expires within a day; refusing")


def _precheck_public_pair(openssl: str, cert: Path, key: Path, host: str) -> None:
    """Refuse a bad --api-cert before anything is written."""

    work = Path(tempfile.mkdtemp(prefix="prepare-secrets-"))
    try:
        os.chmod(work, 0o700)
        ssl = OpenSSL(openssl, work)
        ssl.config("")
        check_public_pair(ssl, cert, key, host)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def ensure_tls(
    out_dir: Path, *, api_host: str, rotate: set[str], api_cert: Path | None, api_key: Path | None,
    openssl: str, state: dict[str, object], stage: Staging, report: Report,
) -> tuple[str, list[str]]:
    """Return the API certificate's origin (``internal``/``external``) and the CA's permitted names."""

    files = out_dir / "files"
    ca_dir = out_dir / "ca"
    _ensure_dir(ca_dir)
    ca_key, ca_cert = ca_dir / "ca.key", files / "internal-ca.crt"
    gateway_key, gateway_cert = files / "gateway-tls.key", files / "gateway-tls.crt"
    api_key_out, api_cert_out = files / "api-tls.key", files / "api-tls.crt"
    for path in (ca_key, ca_cert, gateway_key, gateway_cert, api_key_out, api_cert_out):
        _check_file(path)

    origin = str(state.get("api_tls") or "internal")
    if api_cert is not None:
        api_mode = "supplied"
    elif origin == "external" and "api-tls" not in rotate and api_cert_out.exists():
        api_mode = "external-kept"
    else:
        api_mode = "internal"

    # Nothing here writes to out_dir: new keys and certificates are made in a
    # scratch directory and staged, so a refusal further on leaves no trace.
    work = Path(tempfile.mkdtemp(prefix=".openssl-"))
    try:
        os.chmod(work, 0o700)
        ssl = OpenSSL(openssl, work)
        ssl.config("")
        new_ca = not ca_cert.exists() or "internal-ca" in rotate
        if new_ca:
            ca_names = list(dict.fromkeys((GATEWAY_HOST, api_host)))
            signing_key, signing_cert = work / "staged-ca.key", work / "staged-ca.crt"
            _new_ca(ssl, signing_key, signing_cert, ca_names)
            stage.write(ca_key, signing_key.read_bytes())
            stage.write(ca_cert, signing_cert.read_bytes())
            report.say("rotated" if ca_cert.exists() else "created", ca_cert)
        else:
            signing_key, signing_cert = ca_key, ca_cert
            recorded = state.get("ca_names")
            if recorded is None:
                ca_names = []
                report.pend(ca_cert, "nameConstraints", "a CA without name constraints; --rotate internal-ca")
            elif isinstance(recorded, list) and recorded and all(isinstance(name, str) for name in recorded):
                ca_names = list(recorded)
            else:
                raise Refusal("prepare-secrets.json: malformed ca_names; refusing")
            if api_mode == "internal" and ca_names and api_host not in ca_names:
                raise Refusal(
                    "--api-host: outside the internal CA's name constraints; add --rotate internal-ca "
                    "(the bench then needs the new bench/ca.crt)"
                )
            _check_kept_expiry(ssl, ca_cert, "use --rotate internal-ca", report)
            report.say("kept", ca_cert)

        def sign(host: str, key_out: Path, cert_out: Path, label: str) -> None:
            if not new_ca:
                if not ca_key.exists():
                    raise Refusal(f"{label}: needs ca/ca.key to sign; restore it from its offline copy first")
                _check_file(ca_key)
            staged_key, staged_cert = work / f"staged-{label}.key", work / f"staged-{label}.crt"
            _issue_leaf(ssl, host=host, ca_key=signing_key, ca_cert=signing_cert, key_out=staged_key, cert_out=staged_cert)
            stage.write(key_out, staged_key.read_bytes())
            stage.write(cert_out, staged_cert.read_bytes())
            report.say("rotated" if cert_out.exists() else "created", cert_out)

        # The gateway: always the internal CA, name "gateway" on the backend network.
        if new_ca or not gateway_cert.exists() or not gateway_key.exists() or "gateway-tls" in rotate:
            sign(GATEWAY_HOST, gateway_key, gateway_cert, "gateway-tls")
        else:
            # Expiry first: `openssl verify` also fails an expired certificate,
            # and the operator should read the actual reason.
            _check_kept_expiry(ssl, gateway_cert, "use --rotate gateway-tls", report)
            if not _issued_by(ssl, gateway_cert, ca_cert) or not _covers(ssl, gateway_cert, GATEWAY_HOST):
                raise Refusal("gateway-tls.crt: not an internal-CA certificate for 'gateway'; use --rotate gateway-tls")
            report.say("kept", gateway_cert)

        # The API.
        if api_mode == "supplied":
            assert api_cert is not None and api_key is not None
            check_public_pair(ssl, api_cert, api_key, api_host)
            if not _valid_for(ssl, api_cert, RENEW_WITHIN_DAYS * 86400):
                report.pend(api_cert_out, "expiry", f"--api-cert expires within {RENEW_WITHIN_DAYS} days; renew it")
            new_cert, new_key = _read_bytes(api_cert), _read_bytes(api_key)
            if api_cert_out.exists() and api_key_out.exists():
                same = stage.read(api_cert_out) == new_cert and stage.read(api_key_out) == new_key
                if not same and "api-tls" not in rotate:
                    raise Refusal("api-tls.crt: exists and differs from --api-cert; add --rotate api-tls to replace it")
                if same:
                    report.say("kept", api_cert_out)
                    return "external", ca_names
            existed = api_cert_out.exists()
            stage.write(api_key_out, new_key)
            stage.write(api_cert_out, new_cert)
            report.say("rotated" if existed else "created", api_cert_out)
            return "external", ca_names

        renew = "renew it and pass --api-cert/--api-key with --rotate api-tls"
        if api_mode == "external-kept":
            if not api_key_out.exists() or not _pair_matches(ssl, api_cert_out, api_key_out):
                raise Refusal(f"api-tls.key: does not match api-tls.crt; {renew}")
            if not _covers(ssl, api_cert_out, api_host):
                raise Refusal(f"api-tls.crt: does not cover --api-host; {renew}")
            _check_kept_expiry(ssl, api_cert_out, renew, report)
            report.say("kept", api_cert_out)
            return "external", ca_names
        reissue = (
            new_ca or "api-tls" in rotate or origin == "external"
            or not api_cert_out.exists() or not api_key_out.exists()
        )
        if not reissue:
            _check_kept_expiry(ssl, api_cert_out, "use --rotate api-tls", report)
            if not _issued_by(ssl, api_cert_out, ca_cert):
                raise Refusal("api-tls.crt: not issued by the internal CA; use --rotate api-tls")
            if not _covers(ssl, api_cert_out, api_host):
                raise Refusal("api-tls.crt: does not cover --api-host; use --rotate api-tls")
            report.say("kept", api_cert_out)
            return "internal", ca_names
        sign(api_host, api_key_out, api_cert_out, "api-tls")
        return "internal", ca_names
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise Refusal(f"{path.name}: unreadable; refusing") from exc


# ---------------------------------------------------------------------------
# Secret env files and password files
# ---------------------------------------------------------------------------

_HEADER = (
    "# Generated on this server by tools/production/prepare_secrets.py (RUNBOOK.md §2.3).\n"
    "# Mode 0600.  Never print this file; check a name with: grep -c '^NAME=.' <file>\n"
)


def ensure_password_files(out_dir: Path, stage: Staging, report: Report) -> None:
    for name in ("mariadb-root-password", "mariadb-app-password"):
        path = out_dir / "files" / name
        if stage.exists(path):
            report.say("kept", path)
            continue
        stage.write(path, (_token() + "\n").encode("ascii"))
        report.say("created", path)


def _fill(env: EnvFile, name: str, rotate: bool, report: Report, value: str | None = None) -> str:
    current = env.get(name)
    if current and not rotate:
        report.say("kept", env.path, name)
        return current
    new = value if value is not None else _token()
    env.set(name, new)
    report.say("rotated" if current else "created", env.path, name)
    return new


def preflight_lms_settings(out_dir: Path, env_path: Path) -> None:
    """Refuse unsafe/ambiguous persisted policy before mkdir, keys or TLS work."""

    compose = EnvFile(env_path)
    for raw in compose.lines:
        line = raw.strip()
        if re.match(r"export\s+", line):
            line = re.sub(r"^export\s+", "", line, count=1)
        if line.partition("=")[0].strip() == "RAG_LMS_SYNC_PRINCIPAL":
            raise Refusal("legacy LMS principal setting present; coordinate an explicit migration before retrying")

    app = EnvFile(out_dir / "app.env")
    for name in _LMS_CONTROLLED_NAMES:
        found: list[str] = []
        for raw in app.lines:
            line = raw.strip()
            exported = re.match(r"export\s+", line) is not None
            if exported:
                line = re.sub(r"^export\s+", "", line, count=1)
            key, separator, value = line.partition("=")
            if key.strip() != name:
                continue
            if not separator or exported:
                raise Refusal("noncanonical LMS policy assignment; refusing")
            found.append(value.strip())
        if len(found) > 1:
            raise Refusal("duplicate LMS policy setting; refusing")
        if not found:
            continue
        value = found[0]
        if name == "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD":
            if value != "true":
                raise Refusal("production requires the Student-record policy to be true; refusing")
        elif value and (value == _LEGACY_LMS_PRINCIPAL or _LMS_PRINCIPAL.fullmatch(value) is None):
            raise Refusal("stored LMS principal requires an explicit coordinated migration; refusing")


def _database_url_identity(url: str) -> tuple[str, str]:
    """The user and database a DATABASE_URL connects as; never its password."""

    try:
        parts = urlsplit(url)
        return parts.username or "", parts.path.lstrip("/")
    except ValueError as exc:
        raise Refusal("app.env:DATABASE_URL: not a URL; refusing") from exc


def ensure_secret_envs(
    out_dir: Path, *, rotate: set[str], db_user: str, db_name: str, imports: Sequence[Path], stage: Staging,
    report: Report,
) -> dict[str, str]:
    app = EnvFile(out_dir / "app.env", _HEADER)
    gateway = EnvFile(out_dir / "gateway.env", _HEADER)
    qdrant = EnvFile(out_dir / "qdrant.env", _HEADER)

    # DATABASE_URL: the app password is never rotated here (it needs ALTER USER
    # inside the running MariaDB first, RUNBOOK §8).
    if app.get("DATABASE_URL"):
        if _database_url_identity(app.get("DATABASE_URL")) != (db_user, db_name):
            # MariaDB creates MARIADB_USER/MARIADB_DATABASE on its first start
            # only; a new name needs CREATE USER/DATABASE inside it first.
            raise Refusal(
                "app.env:DATABASE_URL: built for another RAG_DB_USER/RAG_DB_NAME; changing them is a manual "
                "CREATE/ALTER USER inside mariadb-rag and a rebuilt DATABASE_URL (RUNBOOK §8); refusing"
            )
        report.say("kept", app.path, "DATABASE_URL")
    else:
        try:
            password = stage.read(out_dir / "files" / "mariadb-app-password").decode("ascii").strip()
        except UnicodeError as exc:
            raise Refusal("mariadb-app-password: not a URL-safe token; refusing to build DATABASE_URL") from exc
        if not password or not re.fullmatch(r"[A-Za-z0-9_-]+", password):
            raise Refusal("mariadb-app-password: not a URL-safe token; refusing to build DATABASE_URL")
        app.set("DATABASE_URL", f"mysql+pymysql://{db_user}:{password}@mariadb-rag:3306/{db_name}?charset=utf8mb4")
        report.say("created", app.path, "DATABASE_URL")

    _fill(app, "RAVEN_CHAT_SERVICE_TOKEN", "chat-service-token" in rotate, report)
    _fill(app, "RAVEN_CHAT_CURSOR_SECRET", "cursor-secret" in rotate, report)
    _fill(app, "RAVEN_BRIDGE_CALLBACK_TOKEN", "callback-token" in rotate, report)

    # Existing settings were validated before any output directory or TLS work.
    # A custom valid principal is an operator choice, not proof of randomness.
    principal = app.get("RAVEN_LMS_SYNC_PRINCIPAL")
    if not principal:
        principal = f"rag-lms-sync-{secrets.token_hex(16)}@service.invalid"
    _fill(app, "RAVEN_LMS_SYNC_PRINCIPAL", False, report, principal)
    _fill(app, "RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD", False, report, "true")

    # Qdrant: one value in two files.
    app_qdrant, qdrant_key = app.get("RAVEN_LIBRARY_QDRANT_API_KEY"), qdrant.get("QDRANT__SERVICE__API_KEY")
    if "qdrant-api-key" in rotate or not (app_qdrant or qdrant_key):
        value = _token()
        _fill(app, "RAVEN_LIBRARY_QDRANT_API_KEY", True, report, value)
        _fill(qdrant, "QDRANT__SERVICE__API_KEY", True, report, value)
    elif app_qdrant and qdrant_key and app_qdrant != qdrant_key:
        raise Refusal("RAVEN_LIBRARY_QDRANT_API_KEY and QDRANT__SERVICE__API_KEY differ; use --rotate qdrant-api-key")
    else:
        value = app_qdrant or qdrant_key
        _fill(app, "RAVEN_LIBRARY_QDRANT_API_KEY", False, report, value)
        _fill(qdrant, "QDRANT__SERVICE__API_KEY", False, report, value)

    # The gateway key: MODEL_GATEWAY_API_KEY is one entry of GATEWAY_API_KEYS.
    model_key = app.get("MODEL_GATEWAY_API_KEY")
    accepted = [key for key in gateway.get("GATEWAY_API_KEYS").split(",") if key]
    if model_key and model_key not in accepted:
        raise Refusal("MODEL_GATEWAY_API_KEY is not one of GATEWAY_API_KEYS; refusing")
    if accepted and not model_key:
        raise Refusal("GATEWAY_API_KEYS is set but MODEL_GATEWAY_API_KEY is not; refusing")
    if "gateway-api-key" in rotate or not model_key:
        new = _token()
        # The new key first, then the one it replaces, so the gateway accepts
        # both while the application services restart; older ones are dropped.
        keys = [new] + ([model_key] if model_key else [])
        gateway.set("GATEWAY_API_KEYS", ",".join(keys[:MAX_GATEWAY_KEYS]))
        app.set("MODEL_GATEWAY_API_KEY", new)
        status = "rotated" if model_key else "created"
        report.say(status, gateway.path, "GATEWAY_API_KEYS")
        report.say(status, app.path, "MODEL_GATEWAY_API_KEY")
    else:
        report.say("kept", gateway.path, "GATEWAY_API_KEYS")
        report.say("kept", app.path, "MODEL_GATEWAY_API_KEY")

    # Modal: supplied by prepare2's runtime files on the admin machine, moved
    # here without display, and imported by name only.
    imported: dict[str, str] = {}
    for source in imports:
        if not source.is_file():
            raise Refusal(f"{source.name}: --import-env needs a readable file; refusing")
        for name, value in parse_env_values(_read_text(source)).items():
            if (name in MODAL_NAMES or name in MODAL_OPTIONAL_NAMES) and value:
                imported.setdefault(name, value)
    for name in MODAL_NAMES:
        current = gateway.get(name)
        candidate = imported.get(name)
        if candidate and (not current or ("modal" in rotate and candidate != current)):
            gateway.set(name, candidate)
            report.say("rotated" if current else "imported", gateway.path, name)
        elif current:
            report.say("kept", gateway.path, name)
        else:
            if not gateway.has(name):
                gateway.set(name, "")
            report.pend(gateway.path, name, "copy it from prepare2's runtime files with --import-env")
    for name in MODAL_OPTIONAL_NAMES:
        current = gateway.get(name)
        candidate = imported.get(name)
        if candidate and (not current or ("modal" in rotate and candidate != current)):
            gateway.set(name, candidate)
            report.say("rotated" if current else "imported", gateway.path, name)
        elif current:
            report.say("kept", gateway.path, name)

    for env in (app, gateway, qdrant):
        env.save(stage, report)
    return {
        "RAVEN_CHAT_SERVICE_TOKEN": app.get("RAVEN_CHAT_SERVICE_TOKEN"),
        "RAVEN_BRIDGE_CALLBACK_TOKEN": app.get("RAVEN_BRIDGE_CALLBACK_TOKEN"),
        "RAVEN_LMS_SYNC_PRINCIPAL": app.get("RAVEN_LMS_SYNC_PRINCIPAL"),
    }


# ---------------------------------------------------------------------------
# .env.production (no secret) and the bench bundle
# ---------------------------------------------------------------------------


def _authority(host: str, port: int) -> str:
    try:
        if isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address):
            return f"[{host}]:{port}"
    except ValueError:
        pass
    return f"{host}:{port}"


def ensure_compose_env(
    env_path: Path, example: Path, *, out_dir: Path, site: str, authority: str, port: int,
    gateway_key_id: str, native_feedback_key_id: str, operator: dict[str, str], stage: Staging, report: Report,
) -> EnvFile:
    if env_path.is_symlink():
        raise Refusal(f"{env_path.name}: a symlink; refusing")
    if not env_path.parent.exists():
        stage.mkdir(env_path.parent)
    exists = _check_file(env_path)
    if exists:
        env = EnvFile(env_path)
    else:
        if not example.is_file():
            raise Refusal(f"{example.name}: the example to start from is missing; pass --env-example")
        env = EnvFile(env_path)
        env.lines = _read_text(example).splitlines()
        env.exists = False
        for name in OPERATOR_KEYS:
            env.set(name, "")  # the example's values are examples, never defaults
    owned = {
        "RAG_SECRETS_DIR": str(out_dir),
        "RAG_FRAPPE_SITE": site,
        "RAG_API_PORT": str(port),
        "RAG_API_AUTHORITY": authority,
        "RAG_GATEWAY_KEY_ID": gateway_key_id,
        "RAG_NATIVE_FEEDBACK_KEY_ID": native_feedback_key_id,
    }
    for name, value in owned.items():
        if env.get(name) != value:
            env.set(name, value)
            if exists:
                report.say("updated", env_path, name)
    for name, value in operator.items():
        current = env.get(name)
        if value and current != value:
            if current and exists:
                report.say("updated", env_path, name)
            env.set(name, value)
    env.save(stage, report)
    return env


def ensure_bench_bundle(
    out_dir: Path, *, site_config: dict[str, object], api_tls: str, stage: Staging, report: Report
) -> None:
    bench = out_dir / "bench"
    payload = (json.dumps(site_config, indent=1, sort_keys=True) + "\n").encode("utf-8")
    _put(stage, bench / "site-config.json", payload, report)
    if "raven_service_auth_bridge_authority" not in site_config:
        # The bridge refuses to start without it (raven_chat_bridge/service_auth.py).
        report.pend(bench / "site-config.json", "raven_service_auth_bridge_authority", "pass --bench-url")
    ca_copy = bench / "ca.crt"
    if api_tls == "internal":
        _put(stage, ca_copy, stage.read(out_dir / "files" / "internal-ca.crt"), report)
    elif stage.exists(ca_copy):
        stage.remove(ca_copy)
        report.say("removed", ca_copy)


# ---------------------------------------------------------------------------
# --final: refuse while anything the stack needs is missing
# ---------------------------------------------------------------------------


def final_check(out_dir: Path, env: EnvFile, example: Path, report: Report) -> None:
    example_values = parse_env_values(_read_text(example)) if example.is_file() else {}
    for name in OPERATOR_KEYS:
        value = env.get(name)
        if not value or value == example_values.get(name):
            report.pend(
                env.path, name,
                "set it with its option (--release-tag, --bind-ip, --frappe-url, --assistant-user, "
                "--frappe-timezone, --frappe-host-entry)",
            )
    bind_ip = env.get("RAG_API_BIND_IP")
    if bind_ip and bind_ip in {"0.0.0.0", "::", "[::]"}:
        report.pend(env.path, "RAG_API_BIND_IP", "never every interface")
    secret_envs = {"app.env": APP_ENV_NAMES, "gateway.env": GATEWAY_ENV_NAMES, "qdrant.env": QDRANT_ENV_NAMES}
    for filename, names in secret_envs.items():
        path = out_dir / filename
        values = parse_env_values(_read_text(path)) if _check_file(path) else {}
        for name in names:
            if not values.get(name) and f"{filename}:{name}" not in report.pending:
                report.pend(path, name, "missing")
    required_files = (
        "mariadb-root-password", "mariadb-app-password", "api-runtime.json", "gateway-inbound.json",
        "internal-ca.crt", "api-tls.crt", "api-tls.key", "gateway-tls.crt", "gateway-tls.key",
    )
    for name in required_files:
        if not _check_file(out_dir / "files" / name):
            report.pend(out_dir / "files" / name, "file", "missing")
    for name in FRAPPE_KEY_FILES:
        if not _check_file(out_dir / "files" / name):
            report.pend(out_dir / "files" / name, "file", "missing: the university's key:secret, mode 0600")


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------


def _hostname(value: str) -> str:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    host = value.rstrip(".")
    if not host or len(host) > 253 or not all(_HOST_LABEL.match(label) for label in host.split(".")):
        raise argparse.ArgumentTypeError("a DNS name or an IP address")
    return host.lower()


def _site(value: str) -> str:
    if not value or len(value) > 255 or any(char.isspace() or ord(char) < 33 or ord(char) > 126 for char in value):
        raise argparse.ArgumentTypeError("a printable site name without spaces")
    return value


def _prefix(value: str) -> str:
    if not _PREFIX.match(value):
        raise argparse.ArgumentTypeError("lower-case letters, digits and '-', at most 32")
    return value


def _https_base(value: str) -> str:
    parts = urlsplit(value)
    if (
        parts.scheme != "https" or not parts.hostname or parts.username or parts.password
        or parts.path not in {"", "/"} or parts.query or parts.fragment or value.endswith("/")
    ):
        raise argparse.ArgumentTypeError("an https:// base URL with no path, query or trailing slash")
    return value


def _writes_bench(args: argparse.Namespace) -> bool:
    """The bench bundle is the retired bridge's (2026-11-03): written only for an explicit ``--bench-url``."""

    return bool(args.bench_url) and not args.no_bench


def _email(value: str) -> str:
    if not re.fullmatch(r"[^@\s:]{1,64}@[A-Za-z0-9.-]{1,190}", value):
        raise argparse.ArgumentTypeError("a user email")
    return value


def _time_zone(value: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise argparse.ArgumentTypeError("an IANA time zone, e.g. Africa/Khartoum") from None
    return value


def _host_entry(value: str) -> str:
    host, sep, address = value.rpartition(":")
    if not sep:
        raise argparse.ArgumentTypeError("<site>:<address>")
    try:
        ipaddress.ip_address(address)
    except ValueError:
        raise argparse.ArgumentTypeError("<site>:<address> with an IP address") from None
    return f"{_hostname(host)}:{address}"


def _release_tag(value: str) -> str:
    if not _RELEASE_TAG.match(value) or value == "latest":
        raise argparse.ArgumentTypeError("an immutable release tag, never 'latest'")
    return value


def _bind_ip(value: str) -> str:
    try:
        address = ipaddress.ip_address(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("an IP address") from exc
    if address.is_unspecified:
        raise argparse.ArgumentTypeError("never every interface (0.0.0.0 or ::)")
    return str(address)


def _identifier(value: str) -> str:
    if not _DB_IDENTIFIER.match(value):
        raise argparse.ArgumentTypeError("letters, digits and '_' only")
    return value


def _absolute(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("an absolute path")
    return path


def _rotations(value: str) -> list[str]:
    names = [name.strip() for name in value.split(",") if name.strip()]
    unknown = [name for name in names if name not in ROTATABLE]
    if not names or unknown:
        raise argparse.ArgumentTypeError(f"one or more of: {', '.join(ROTATABLE)}")
    return names


def build_parser() -> argparse.ArgumentParser:
    repository = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(
        prog="prepare_secrets.py",
        description="Generate the production secrets on this server; prints names and statuses only.",
    )
    parser.add_argument("--site", required=True, type=_site, help="RAG_FRAPPE_SITE: the site the bridge signs for")
    parser.add_argument("--api-host", required=True, type=_hostname, help="the DNS name or IP the bench uses for the API")
    parser.add_argument("--api-port", type=int, default=8443, help="RAG_API_PORT (default 8443)")
    parser.add_argument("--out-dir", required=True, type=_absolute, help="RAG_SECRETS_DIR, e.g. /opt/rag-assistant/secrets")
    parser.add_argument("--env-file", type=_absolute, help="the Compose .env.production (default <out-dir>/../config/.env.production)")
    parser.add_argument(
        "--env-example", type=_absolute,
        default=repository / "infrastructure" / "production" / ".env.production.example",
        help="the example .env.production starts from",
    )
    parser.add_argument("--key-prefix", type=_prefix, default="prod", help="key ids are <prefix>-<purpose>-v<n> (default prod)")
    parser.add_argument("--api-cert", type=_absolute, help="a public certificate chain for --api-host (e.g. Let's Encrypt)")
    parser.add_argument("--api-key", type=_absolute, help="the private key of --api-cert")
    parser.add_argument("--frappe-url", type=_https_base, help="RAG_FRAPPE_BASE_URL, the Frappe site's https URL")
    parser.add_argument("--assistant-user", type=_email, help="RAG_FRAPPE_ASSISTANT_USER, the assistant (bot) user")
    parser.add_argument("--frappe-timezone", type=_time_zone, help="RAG_FRAPPE_TIMEZONE, the site's System Settings time zone")
    parser.add_argument(
        "--frappe-host-entry", type=_host_entry,
        help="RAG_FRAPPE_HOST_ENTRY, <site>:<address> the containers resolve the site to",
    )
    parser.add_argument("--bench-url", type=_https_base, help="legacy bridge bundle only: the bench's https base URL")
    parser.add_argument("--bind-ip", type=_bind_ip, help="RAG_API_BIND_IP, the host address the bench reaches")
    parser.add_argument("--release-tag", type=_release_tag, help="sets RAG_APP_IMAGE and RAG_GATEWAY_IMAGE to rag-assistant-*:<tag>")
    parser.add_argument("--db-user", type=_identifier, help="RAG_DB_USER (default: the env file's, else rag_app)")
    parser.add_argument("--db-name", type=_identifier, help="RAG_DB_NAME (default: the env file's, else rag_assistant)")
    parser.add_argument(
        "--bench-keyring-dir", type=_absolute,
        help="where the bridge-*.json files will live on the bench (default <bench>/sites/<site>/private/service-auth)",
    )
    parser.add_argument(
        "--bench-root", type=_absolute, default=Path("/home/frappe/frappe-bench"),
        help="the bench directory, used for the default --bench-keyring-dir",
    )
    parser.add_argument("--import-env", type=_absolute, action="append", default=[], help="a file holding the Modal names for gateway.env (repeatable)")
    parser.add_argument("--rotate", type=_rotations, action="append", default=[], help=f"replace these secrets: {', '.join(ROTATABLE)}")
    parser.add_argument("--retire-after-hours", type=int, default=24, help="how long a rotated service-auth key still verifies (default 24)")
    parser.add_argument(
        "--no-bench", action="store_true",
        help="do not write bench/ (after it was moved to the bench; a run without it writes it again)",
    )
    parser.add_argument("--final", action="store_true", help="exit 3 while anything the stack needs is still a placeholder")
    parser.add_argument("--openssl", default=shutil.which("openssl") or "openssl", help="the openssl binary")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    rotate = {name for group in args.rotate for name in group}
    if not 1 <= args.api_port <= 65535:
        parser.error("--api-port: 1..65535")
    if (args.api_cert is None) != (args.api_key is None):
        parser.error("--api-cert and --api-key go together")
    if not 1 <= args.retire_after_hours <= 24 * 30:
        parser.error("--retire-after-hours: 1..720")
    if args.no_bench and rotate & BENCH_ROTATIONS:
        parser.error("--no-bench: this rotation changes what the bench holds; run without --no-bench")
    out_dir: Path = args.out_dir
    env_path: Path = args.env_file or out_dir.parent / "config" / ".env.production"
    report = Report(out_dir)
    old_umask = os.umask(0o077)
    try:
        if out_dir.is_symlink():
            raise Refusal(f"{out_dir.name}: a symlink; refusing")
        if not out_dir.parent.is_dir():
            raise Refusal(f"{out_dir.parent}: the parent of --out-dir must exist")
        preflight_lms_settings(out_dir, env_path)
        _ensure_dir(out_dir)
        for sub in ("files", "optional", "keyrings", "bench", "ca"):
            _ensure_dir(out_dir / sub)
        if shutil.which(args.openssl) is None and not Path(args.openssl).is_file():
            raise Refusal("openssl: not found; install it or pass --openssl")
        if args.api_cert is not None:
            _precheck_public_pair(args.openssl, args.api_cert, args.api_key, args.api_host)

        state_path = out_dir / "prepare-secrets.json"
        state: dict[str, object] = {}
        if _check_file(state_path):
            try:
                decoded = json.loads(_read_text(state_path))
            except json.JSONDecodeError as exc:
                raise Refusal("prepare-secrets.json: malformed; refusing") from exc
            if not isinstance(decoded, dict):
                raise Refusal("prepare-secrets.json: malformed; refusing")
            state = decoded
        if state.get("site") not in {None, args.site}:
            raise Refusal("--site: differs from the site these secrets are bound to; a new site needs a new --out-dir")
        if state.get("key_prefix") not in {None, args.key_prefix}:
            raise Refusal("--key-prefix: differs from the existing keyrings' prefix; refusing")
        if state.get("api_host") not in {None, args.api_host} and not rotate & {"api-tls", "internal-ca"}:
            raise Refusal("--api-host: changed; the API certificate must follow, add --rotate api-tls (or internal-ca)")

        existing_env = parse_env_values(_read_text(env_path)) if _check_file(env_path) else {}
        db_user = args.db_user or existing_env.get("RAG_DB_USER") or "rag_app"
        db_name = args.db_name or existing_env.get("RAG_DB_NAME") or "rag_assistant"
        if not (_DB_IDENTIFIER.match(db_user) and _DB_IDENTIFIER.match(db_name)):
            raise Refusal("RAG_DB_USER/RAG_DB_NAME: letters, digits and '_' only; refusing")

        # Everything below is staged; nothing is written before stage.commit().
        stage = Staging()
        api_tls, ca_names = ensure_tls(
            out_dir, api_host=args.api_host, rotate=rotate, api_cert=args.api_cert, api_key=args.api_key,
            openssl=args.openssl, state=state, stage=stage, report=report,
        )
        gateway_key_id, native_feedback_key_id = ensure_keyrings(
            out_dir, site=args.site, prefix=args.key_prefix, rotate="service-auth" in rotate,
            grace=args.retire_after_hours * 3600, stage=stage, report=report, write_bench=_writes_bench(args),
        )
        ensure_password_files(out_dir, stage, report)
        tokens = ensure_secret_envs(
            out_dir, rotate=rotate, db_user=db_user, db_name=db_name, imports=args.import_env, stage=stage,
            report=report,
        )
        authority = _authority(args.api_host, args.api_port)
        operator = {
            "RAG_FRAPPE_BASE_URL": args.frappe_url or "",
            "RAG_FRAPPE_ASSISTANT_USER": args.assistant_user or "",
            "RAG_FRAPPE_TIMEZONE": args.frappe_timezone or "",
            "RAG_FRAPPE_HOST_ENTRY": args.frappe_host_entry or "",
            "RAG_API_BIND_IP": args.bind_ip or "",
            "RAG_APP_IMAGE": f"rag-assistant-app:{args.release_tag}" if args.release_tag else "",
            "RAG_GATEWAY_IMAGE": f"rag-assistant-gateway:{args.release_tag}" if args.release_tag else "",
        }
        if args.db_user:
            operator["RAG_DB_USER"] = args.db_user
        if args.db_name:
            operator["RAG_DB_NAME"] = args.db_name
        env = ensure_compose_env(
            env_path, args.env_example, out_dir=out_dir, site=args.site, authority=authority, port=args.api_port,
            gateway_key_id=gateway_key_id, native_feedback_key_id=native_feedback_key_id, operator=operator, stage=stage, report=report,
        )

        keyring_dir = args.bench_keyring_dir or args.bench_root / "sites" / args.site / "private" / "service-auth"
        site_config: dict[str, object] = {
            "raven_chat_service_url": f"https://{authority}",
            "raven_chat_service_token": tokens["RAVEN_CHAT_SERVICE_TOKEN"],
            "raven_chat_callback_token": tokens["RAVEN_BRIDGE_CALLBACK_TOKEN"],
            "raven_chat_bridge_native_feedback_key_id": native_feedback_key_id,
            "raven_service_auth_mode": "signed",
            "raven_service_auth_environment": "production",
            "raven_service_auth_api_authority": authority,
            "raven_chat_bridge_lms_sync_principal": tokens["RAVEN_LMS_SYNC_PRINCIPAL"],
            "raven_chat_bridge_require_student_record": True,
        }
        bench_url = args.bench_url
        if bench_url:
            site_config["raven_service_auth_bridge_authority"] = urlsplit(bench_url).netloc
        for filename, key in BENCH_KEYRING_CONFIG.items():
            site_config[key] = str(keyring_dir / filename)
        if _writes_bench(args):
            ensure_bench_bundle(out_dir, site_config=site_config, api_tls=api_tls, stage=stage, report=report)

        new_state: dict[str, object] = {
            "site": args.site, "key_prefix": args.key_prefix, "api_host": args.api_host,
            "api_port": args.api_port, "api_tls": api_tls,
        }
        if ca_names:
            new_state["ca_names"] = ca_names
        _put(stage, state_path, (json.dumps(new_state, indent=1, sort_keys=True) + "\n").encode("utf-8"), report)

        stage.commit()
        report.flush()

        print("next: sudo chown 999:999 files/mariadb-root-password files/mariadb-app-password (RUNBOOK §2.3)")
        if api_tls == "internal":
            print("note: the API certificate is from the internal CA; the bench must trust bench/ca.crt (RUNBOOK §0 O3)")
        if args.final:
            final_check(out_dir, env, args.env_example, report)
            if report.pending:
                print(f"final: {len(report.pending)} pending; the stack is not ready", file=sys.stderr)
                return EXIT_PENDING
            print("final: ok")
        return EXIT_OK
    except Refusal as exc:
        print(f"refused: {exc}; nothing was written", file=sys.stderr)
        return EXIT_REFUSED
    finally:
        os.umask(old_umask)


if __name__ == "__main__":
    raise SystemExit(main())
