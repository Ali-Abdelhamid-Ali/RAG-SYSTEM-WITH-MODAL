#!/usr/bin/env python3
"""ROOT SERVER ONLY: generate a separate replay CA/key, leaf and narrow Redis ACL.

The CA private key never enters the replay container or the bench. No existing
files are overwritten. This tool never invokes Docker or reads any environment.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from urllib.parse import urlencode

ROOT = Path("/opt/rag-bridge-replay/secrets")


def write_private(path: Path, value: str, *, uid: int = 0, gid: int = 0) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(value)
    os.chown(path, uid, gid)


def openssl(*args: str) -> None:
    result = subprocess.run(["openssl", *args], capture_output=True, check=False, timeout=30)
    if result.returncode:
        raise ValueError("replay certificate operation failed; incomplete files retained for review")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uid", type=int, required=True)
    parser.add_argument("--gid", type=int, required=True)
    parser.add_argument("--bench-ca-path", required=True)
    args = parser.parse_args()
    if os.geteuid() != 0 or args.uid <= 0 or args.gid <= 0:
        raise ValueError("root and verified nonroot image UID/GID required")
    bench_ca = Path(args.bench_ca_path)
    if not bench_ca.is_absolute() or ".." in bench_ca.parts or any(c in str(bench_ca) for c in "\n\r\x00"):
        raise ValueError("explicit approved absolute bench CA path required")
    os.umask(0o077)
    # Refuse any pre-existing secret root: a rerun must be reviewed, never overwrite keys.
    for parent in ROOT.parents:
        if parent.is_symlink() or not parent.is_dir() or parent.stat().st_uid != 0 or parent.stat().st_mode & 0o022:
            raise ValueError("private root ancestor unsafe")
    ROOT.mkdir(mode=0o700, exist_ok=False)
    private = ROOT / "ca-private"
    private.mkdir(mode=0o700)
    tls = ROOT / "tls"
    tls.mkdir(mode=0o700)
    ca_key, ca_cert = private / "replay-ca.key", tls / "replay-ca.crt"
    leaf_key, leaf_cert, csr = tls / "replay.key", tls / "replay.crt", private / "replay.csr"
    openssl("req", "-x509", "-newkey", "rsa:3072", "-nodes", "-sha256", "-days", "365", "-subj", "/CN=RAG Bridge Replay CA", "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0", "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", str(ca_key), "-out", str(ca_cert))
    openssl("req", "-new", "-newkey", "rsa:3072", "-nodes", "-sha256", "-subj", "/CN=RAG Bridge Replay", "-keyout", str(leaf_key), "-out", str(csr))
    extensions = private / "leaf.ext"
    write_private(extensions, "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=IP:100.84.70.7\n")
    openssl("x509", "-req", "-in", str(csr), "-CA", str(ca_cert), "-CAkey", str(ca_key), "-set_serial", str(secrets.randbits(128) or 1), "-days", "90", "-sha256", "-extfile", str(extensions), "-out", str(leaf_cert))
    openssl("verify", "-CAfile", str(ca_cert), "-verify_ip", "100.84.70.7", str(leaf_cert))
    password = secrets.token_hex(32)
    digest = hashlib.sha256(password.encode()).hexdigest()
    write_private(ROOT / "health-password", password + "\n", uid=args.uid, gid=args.gid)
    os.chmod(ROOT / "health-password", 0o400)
    write_private(ROOT / "health-auth.json", json.dumps({"username": "rag_replay", "password": password}) + "\n")
    write_private(ROOT / "replay.acl", f"user default off\nuser rag_replay on #{digest} ~raven:service-auth:nonce:v1:* +ping +set +config|get +info\n", uid=args.uid, gid=args.gid)
    query = urlencode({"protocol": "2", "ssl_cert_reqs": "required", "ssl_check_hostname": "true", "ssl_ca_certs": str(bench_ca)})
    write_private(ROOT / "bench-replay-url", f"rediss://rag_replay:{password}@100.84.70.7:16379/0?{query}\n")
    for path in tls.iterdir():
        os.chown(path, args.uid, args.gid)
        os.chmod(path, 0o400 if path == leaf_key else 0o444)
    os.chown(tls, args.uid, args.gid)
    os.chmod(tls, 0o500)
    os.chmod(ROOT / "replay.acl", 0o400)
    print("independent replay TLS and ACL generated; no secret output")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, subprocess.TimeoutExpired):
        print("replay provisioning refused; private partial files retained", file=sys.stderr)
        sys.exit(1)
