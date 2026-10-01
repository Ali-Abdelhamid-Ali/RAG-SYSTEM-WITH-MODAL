#!/usr/bin/env python3
"""Create isolated-only least-privilege RFC 9421 keyring files.

The script intentionally prints no key material. It refuses to overwrite an
existing directory, so rotation is an explicit future operation rather than a
silent credential replacement.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import secrets
import stat
import sys

ROOT = Path(__file__).resolve().parent
TARGET = ROOT / ".service-auth"
AUTH_ENV = ROOT / ".auth.runtime.env"
SITE = "raven.localhost"

# Every purpose gets a different secret. Each counterpart receives only the
# key(s) it needs to sign or verify, never a universal keyring.
LAYOUT = {
    "bridge-outbound.json": ("jobs", "chat-metadata"),
    "bridge-result.json": ("result-write",),
    "bridge-read.json": ("native-read",),
    "bridge-stream.json": ("stream-relay",),
    "api-inbound.json": ("jobs", "chat-metadata"),
    "api-result.json": ("result-write",),
    "api-read.json": ("native-read",),
    "api-stream.json": ("stream-relay",),
    "api-gateway.json": ("gateway",),
    "gateway-inbound.json": ("gateway",),
}


def _entry(purpose: str, secret: bytes) -> dict[str, object]:
    return {
        "key_id": f"isolated-{purpose}-v1",
        "purpose": purpose,
        "site": SITE,
        "secret": base64.b64encode(secret).decode("ascii"),
        "status": "active",
        "not_after": None,
    }


def main() -> int:
    if TARGET.exists():
        if not TARGET.is_dir() or any(not (TARGET / name).is_file() for name in LAYOUT):
            raise SystemExit("isolated service-auth keyring directory is incomplete; refusing to overwrite")
    else:
        TARGET.mkdir(mode=0o700)
        os.chmod(TARGET, 0o700)
        secrets_by_purpose = {purpose: secrets.token_bytes(32) for purposes in LAYOUT.values() for purpose in purposes}
        for filename, purposes in LAYOUT.items():
            destination = TARGET / filename
            encoded = json.dumps([_entry(purpose, secrets_by_purpose[purpose]) for purpose in purposes], separators=(",", ":"))
            descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(encoded)
                handle.write("\n")
            os.chmod(destination, 0o600)
    # FastAPI performs both inbound verification and outbound signing for
    # five distinct purposes. It receives this single aggregate file only;
    # the bridge and Gateway retain narrower files.
    api_runtime = TARGET / "api-runtime.json"
    api_inputs = ("api-inbound.json", "api-result.json", "api-read.json", "api-stream.json", "api-gateway.json")
    if not api_runtime.exists():
        records: list[dict[str, object]] = []
        for filename in api_inputs:
            decoded = json.loads((TARGET / filename).read_text(encoding="utf-8"))
            if not isinstance(decoded, list):
                raise SystemExit("isolated service-auth keyring is invalid; refusing to assemble API keyring")
            records.extend(decoded)
        descriptor = os.open(api_runtime, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(records, separators=(",", ":")))
            handle.write("\n")
        os.chmod(api_runtime, 0o600)
    if not AUTH_ENV.exists():
        descriptor = os.open(AUTH_ENV, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write("RAVEN_ISOLATED_CURSOR_SECRET=" + secrets.token_urlsafe(48) + "\n")
        os.chmod(AUTH_ENV, 0o600)
    # Deliberately no filenames or permissions in stdout: caller can use
    # git-check-ignore/stat independently without disclosing mount topology.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
