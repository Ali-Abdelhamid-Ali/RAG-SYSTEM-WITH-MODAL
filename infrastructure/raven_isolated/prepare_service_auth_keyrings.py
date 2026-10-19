#!/usr/bin/env python3
"""Provision isolated-only, least-privilege RFC 9421 keyrings safely.

The first run creates the base keyrings.  Later runs append only newly declared
purpose files and regenerate the derived API aggregate atomically.  Existing
purpose keys are decoded and reused; this tool never silently rotates them.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
from pathlib import Path
import secrets
import stat
import tempfile

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / ".service-auth"
AUTH_ENV = ROOT / ".auth.runtime.env"
SITE = "raven.localhost"

# Each counterpart receives only the purpose keys it must sign or verify.
# Library keys are separate from normal Raven job keys, so an existing bridge
# request path cannot sign library traffic unless its dedicated keyring exists.
#
# The ADMIN purpose follows the same rule and gets its own file on each side.
# It exists to sign exactly one request -- the identity-retirement
# confirmation the ``after_delete`` hook posts to
# ``POST /v1/admin/identity-retirements`` -- so it is deliberately *not* added
# to ``bridge-outbound.json``.  Widening that file would let the ordinary chat
# handoff path sign an administrator action, which is the one thing separate
# purposes exist to prevent; and because every existing file is read back with
# ``expected_purposes``, a later attempt to add "admin" to another keyring is
# refused here rather than quietly accepted.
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


def _entry(purpose: str, secret: bytes) -> dict[str, object]:
    return {
        "key_id": f"isolated-{purpose}-v1",
        "purpose": purpose,
        "site": SITE,
        "secret": base64.b64encode(secret).decode("ascii"),
        "status": "active",
        "not_after": None,
    }


def _read_records(path: Path, *, expected_purposes: tuple[str, ...] | None = None) -> list[dict[str, object]]:
    try:
        # ``lstat``, not ``stat``: a symlink pointing at a mode-0600 regular
        # file passes every check ``stat`` can make while the bytes actually
        # read come from somewhere this script never inspected.  ``lstat``
        # reports the link itself, which is not ``S_ISREG``, so the link is
        # refused rather than followed.
        metadata = path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ValueError
        decoded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise SystemExit("isolated service-auth keyring is invalid; refusing to overwrite") from exc
    if not isinstance(decoded, list) or not decoded:
        raise SystemExit("isolated service-auth keyring is invalid; refusing to overwrite")
    records: list[dict[str, object]] = []
    purposes: set[str] = set()
    for record in decoded:
        if not isinstance(record, dict):
            raise SystemExit("isolated service-auth keyring is invalid; refusing to overwrite")
        purpose = record.get("purpose")
        secret = record.get("secret")
        if (
            not isinstance(purpose, str) or purpose in purposes or record.get("site") != SITE
            or not isinstance(secret, str) or record.get("status") not in {"active", "retiring", "revoked"}
        ):
            raise SystemExit("isolated service-auth keyring is invalid; refusing to overwrite")
        try:
            if len(base64.b64decode(secret, validate=True)) != 32:
                raise ValueError
        except (ValueError, binascii.Error) as exc:
            raise SystemExit("isolated service-auth keyring is invalid; refusing to overwrite") from exc
        purposes.add(purpose)
        records.append(record)
    if expected_purposes is not None and purposes != set(expected_purposes):
        raise SystemExit("isolated service-auth keyring purpose set is invalid; refusing to overwrite")
    return records


def _write_new(path: Path, records: list[dict[str, object]]) -> None:
    payload = json.dumps(records, separators=(",", ":")) + "\n"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(payload)
    os.chmod(path, 0o600)


def _replace_atomically(path: Path, records: list[dict[str, object]]) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(records, separators=(",", ":")) + "\n")
        os.replace(temporary_path, path)
        os.chmod(path, 0o600)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _secret_bytes(record: dict[str, object]) -> bytes:
    secret = record["secret"]
    assert isinstance(secret, str)
    return base64.b64decode(secret, validate=True)


def _ensure_keyrings() -> None:
    # A symlinked keyring directory would place every file this script writes
    # somewhere it never checked, including a dangling link ``exists()`` reports
    # as absent and ``mkdir`` would then fail on.
    if TARGET.is_symlink():
        raise SystemExit("isolated service-auth keyring directory is invalid; refusing to overwrite")
    if TARGET.exists():
        if not TARGET.is_dir() or TARGET.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise SystemExit("isolated service-auth keyring directory is invalid; refusing to overwrite")
    else:
        TARGET.mkdir(mode=0o700)
        os.chmod(TARGET, 0o700)

    secrets_by_purpose: dict[str, bytes] = {}
    for filename, purposes in LAYOUT.items():
        path = TARGET / filename
        if not path.exists():
            continue
        for record in _read_records(path, expected_purposes=purposes):
            purpose = record["purpose"]
            assert isinstance(purpose, str)
            secret = _secret_bytes(record)
            existing = secrets_by_purpose.setdefault(purpose, secret)
            if existing != secret:
                raise SystemExit("isolated service-auth purpose key conflict; refusing to overwrite")

    for filename, purposes in LAYOUT.items():
        path = TARGET / filename
        if path.exists():
            continue
        records: list[dict[str, object]] = []
        for purpose in purposes:
            secret = secrets_by_purpose.setdefault(purpose, secrets.token_bytes(32))
            records.append(_entry(purpose, secret))
        _write_new(path, records)

    # api-runtime is an aggregate derived solely from the narrowly scoped API
    # verifier/signer files. Rebuilding it preserves each purpose key and makes
    # a newly added purpose available without rewriting any source keyring.
    aggregate: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for filename in API_INPUTS:
        for record in _read_records(TARGET / filename, expected_purposes=LAYOUT[filename]):
            identity = (str(record["key_id"]), str(record["purpose"]))
            if identity in seen:
                raise SystemExit("isolated service-auth aggregate keyring is invalid; refusing to overwrite")
            seen.add(identity)
            aggregate.append(record)
    runtime = TARGET / "api-runtime.json"
    if runtime.exists():
        existing = _read_records(runtime)
        by_identity = {(str(record["key_id"]), str(record["purpose"])): record for record in aggregate}
        for record in existing:
            identity = (str(record["key_id"]), str(record["purpose"]))
            known = by_identity.get(identity)
            if known is not None and known != record:
                raise SystemExit("isolated service-auth aggregate key conflict; refusing to overwrite")
            if known is None:
                aggregate.append(record)
    _replace_atomically(runtime, aggregate)


def _ensure_cursor_secret() -> None:
    if AUTH_ENV.is_symlink():
        raise SystemExit("isolated auth runtime file is invalid; refusing to overwrite")
    if AUTH_ENV.exists():
        metadata = AUTH_ENV.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise SystemExit("isolated auth runtime file is invalid; refusing to overwrite")
        return
    descriptor = os.open(AUTH_ENV, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write("RAVEN_ISOLATED_CURSOR_SECRET=" + secrets.token_urlsafe(48) + "\n")
    os.chmod(AUTH_ENV, 0o600)


def _ensure_native_feedback_binding() -> None:
    bridge = _read_records(TARGET / 'bridge-native-feedback.json', expected_purposes=('native-feedback',))
    api = _read_records(TARGET / 'api-native-feedback.json', expected_purposes=('native-feedback',))
    if bridge != api or len(bridge) != 1 or bridge[0]['status'] != 'active':
        raise SystemExit('isolated native feedback key binding is invalid; refusing')
    key_id = bridge[0].get('key_id')
    if not isinstance(key_id, str) or not key_id or len(key_id) > 128 or not key_id.isascii() or any(not(c.isalnum()or c in '-_.')for c in key_id):
        raise SystemExit('isolated native feedback key binding is invalid; refusing')
    name = 'RAVEN_ISOLATED_NATIVE_FEEDBACK_KEY_ID'
    lines = AUTH_ENV.read_text(encoding='utf-8').splitlines()
    retained = [line for line in lines if line.partition('=')[0].strip() != name]
    value = '\n'.join([*retained, name + '=' + key_id]) + '\n'
    descriptor, temporary = tempfile.mkstemp(prefix='.native-feedback-', dir=AUTH_ENV.parent)
    try:
        with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
            handle.write(value); handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, AUTH_ENV)
    finally:
        if os.path.exists(temporary): os.unlink(temporary)


def main() -> int:
    _ensure_keyrings()
    _ensure_cursor_secret()
    _ensure_native_feedback_binding()
    # Deliberately no filenames, environment values, or key material in stdout.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
