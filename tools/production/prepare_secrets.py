#!/usr/bin/env python3
"""Generate least-privilege A0 secrets locally; no callback/native-reader credentials.

All files 0600, directories 0700. Runtime mounts are read-only; export bench/
securely and remove its local copy. Backup key must be escrowed separately.
An existing legacy secrets directory is refused; it is never silently reused.
"""
from __future__ import annotations

import argparse
import base64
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
from typing import Sequence

try:
    from tools.production.runtime_secrets import project
except ModuleNotFoundError:
    from runtime_secrets import project

EXIT_OK, EXIT_REFUSED, EXIT_PENDING = 0, 2, 3
CA_DAYS, LEAF_DAYS = 1825, 90
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")


class Refusal(Exception):
    """A reason to stop.  The message never carries a secret value."""


def _token() -> str:
    # [A-Za-z0-9_-] only: safe in a URL, an env file and a JSON string.
    return secrets.token_urlsafe(48)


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


def _pair_matches(ssl: OpenSSL, cert: Path, key: Path) -> bool:
    public_from_cert = ssl.run("read the certificate public key", "x509", "-in", str(cert), "-noout", "-pubkey").stdout
    public_from_key = ssl.run("read the private key's public half", "pkey", "-in", str(key), "-passin", "pass:", "-pubout").stdout
    return bool(public_from_cert.strip()) and public_from_cert.strip() == public_from_key.strip()


def _issued_by(ssl: OpenSSL, cert: Path, ca_cert: Path) -> bool:
    return ssl.run(
        "verify against the internal CA", "verify", "-CAfile", str(ca_cert), "-purpose", "sslserver", str(cert), check=False
    ).returncode == 0


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise Refusal(f"{path.name}: unreadable; refusing") from exc

PURPOSES = ('control', 'files', 'results', 'vault', 'gateway', 'replay')
RUNTIME = {
    'api': ('control', 'files', 'results', 'replay'),
    'dispatcher': ('control', 'results', 'gateway'),
    'mediated-writer': ('files',),
    'gateway': ('gateway',),
    'bench': ('control', 'files', 'results', 'vault'),
}


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--site', required=True)
    parser.add_argument('--api-host', required=True)
    parser.add_argument('--out-dir', required=True, type=Path)
    parser.add_argument('--bind-ip')
    parser.add_argument('--db-user', default='rag_app')
    parser.add_argument('--db-name', default='rag_assistant')
    parser.add_argument('--openssl', default=next((p for p in ('/opt/homebrew/opt/openssl@3/bin/openssl', '/usr/local/opt/openssl@3/bin/openssl') if Path(p).is_file()), shutil.which('openssl') or 'openssl'))
    parser.add_argument('--final', action='store_true')
    parser.add_argument('--no-bench', action='store_true', help='after export/removal, keep the native vault key off the RAG host')
    parser.add_argument('--rotate', choices=PURPOSES, action='append', default=[])
    return parser


def main(argv: Sequence[str] | None = None):
    args = build_parser().parse_args(argv)
    out = args.out_dir
    mask = os.umask(0o077)
    try:
        for name in (args.site, args.api_host):
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', name):
                raise Refusal('invalid host or site')
        if not all(re.fullmatch(r'[A-Za-z0-9_]{1,64}', s) for s in (args.db_user, args.db_name)):
            raise Refusal('invalid database identity')
        if args.bind_ip and ipaddress.ip_address(args.bind_ip) not in ipaddress.ip_network('100.64.0.0/10'):
            raise Refusal('API bind must be a tailnet IPv4 address')
        if not out.is_absolute() or out.is_symlink() or any(p.is_symlink() for p in out.parents):
            raise Refusal('absolute non-symlink secrets directory required')
        if (out / 'app.env').exists() or (out / 'keyrings').exists():
            raise Refusal('legacy callback/native-reader secrets refused; use a new A0 directory')
        state_path = out / 'prepare-secrets.json'
        state = {}
        if _check_file(state_path):
            state = json.loads(_read_text(state_path))
        identity = {'site': args.site, 'api_host': args.api_host, 'db_user': args.db_user, 'db_name': args.db_name}
        if state and state != identity:
            raise Refusal('existing secrets bound to another site, host or database')
        # Preflight the complete tree before staging any file changes.
        if out.exists():
            _ensure_dir(out)
            for path in out.rglob('*'):
                _ensure_dir(path) if path.is_dir() else _check_file(path)
        else:
            out.mkdir(mode=0o700, parents=True)
        stage, report = Staging(), Report(out)
        for relative in ('files', 'ca', 'keys', 'runtime', 'backup', 'bench', *('runtime/' + s for s in RUNTIME if s != 'bench')):
            _ensure_dir(out / relative)
        def put(path, data):
            _put(stage, path, data, report)
        def secret(relative, *, rotate=False, size=48):
            path = out / relative
            if stage.exists(path) and not rotate:
                value = stage.read(path).strip()
                if not re.fullmatch(('[0-9a-f]{' + str(size * 2) + '}').encode(), value):
                    raise Refusal('invalid generated secret file')
                return value
            if state and not stage.exists(path):
                raise Refusal('existing secret material missing; refusing regeneration')
            value = secrets.token_hex(size).encode()
            put(path, value + b'\n')
            return value
        keys = {}
        for purpose in PURPOSES:
            if purpose == 'vault' and args.no_bench:
                if purpose in args.rotate:
                    raise Refusal('vault rotation belongs on the native host after export')
                continue
            path = out / ('bench' if purpose == 'vault' else 'keys') / (purpose + '.json')
            if state and not stage.exists(path):
                raise Refusal('existing purpose key missing; refusing regeneration; use --no-bench for exported vault')
            if stage.exists(path):
                old = json.loads(stage.read(path))
                now = int(time.time())
                if not isinstance(old, list) or not old:
                    raise Refusal('inconsistent purpose keyring')
                for record in old:
                    if not isinstance(record, dict) or record.get('site') != args.site or record.get('purpose') != purpose:
                        raise Refusal('inconsistent purpose keyring')
                    if not re.fullmatch(r'prod-' + purpose + r'-v[1-9][0-9]*', record.get('key_id', '')):
                        raise Refusal('invalid key identifier')
                    if len(base64.b64decode(record.get('secret', ''), validate=True)) != 32:
                        raise Refusal('invalid purpose secret')
                    if record.get('status') not in {'active', 'retiring', 'revoked'}:
                        raise Refusal('invalid purpose key status')
                if sum(record['status'] == 'active' for record in old) != 1:
                    raise Refusal('one active key per purpose required')
                if purpose not in args.rotate:
                    keys[purpose] = stage.read(path)
                    continue
                version = max(int(record['key_id'].rsplit('-v', 1)[1]) for record in old) + 1
            else:
                version = 1
            record = {'key_id': f'prod-{purpose}-v{version}', 'purpose': purpose, 'site': args.site, 'secret': base64.b64encode(secrets.token_bytes(32)).decode(), 'status': 'active', 'not_after': None}
            records = [record]
            if stage.exists(path):
                records = [{**r, 'status': 'retiring', 'not_after': now + 600} for r in old if r['status'] == 'active'] + records
            keys[purpose] = (json.dumps(records, sort_keys=True) + '\n').encode()
            put(path, keys[purpose])
        for service, purposes in RUNTIME.items():
            if service == 'bench' and args.no_bench:
                continue
            directory = out / ('bench' if service == 'bench' else 'runtime/' + service)
            for purpose in purposes:
                put(directory / (purpose + '.json'), keys[purpose])
        for service in ('retrieval',):
            _ensure_dir(out / ('runtime/' + service))
        project(out=out, site=args.site, seeds=keys, put=put, secret=secret, no_bench=args.no_bench)
        root_password = secret('files/mariadb-root-password')
        db_password = secret('files/mariadb-app-password')
        backup = secret('backup/backup.key', size=64)
        del root_password, backup
        read = secret('keys/qdrant-read.key')
        write = secret('keys/qdrant-write.key')
        for service in ('api', 'dispatcher'):
            put(out / 'runtime' / service / 'qdrant-read.key', read + b'\n')
        put(out / 'runtime/mediated-writer/qdrant-write.key', write + b'\n')
        _ensure_dir(out / 'runtime/qdrant')
        put(out / 'runtime/qdrant/qdrant.env', b'QDRANT__SERVICE__API_KEY=' + write + b'\nQDRANT__SERVICE__READ_ONLY_API_KEY=' + read + b'\n')
        for service in ('api', 'dispatcher', 'mediated-writer', 'gateway'):
            put(out / 'runtime' / service / 'database.env', f'DATABASE_URL=mysql+pymysql://{args.db_user}:{db_password.decode()}@mariadb-rag:3306/{args.db_name}?charset=utf8mb4\n'.encode())
        modal = out / 'runtime/gateway/modal-proxy-token'
        if not stage.exists(modal):
            put(modal, b'')  # Only the university workspace owner can supply this.
        # Certificates retained on repeat runs, expiry/name/key pairing rechecked.
        with tempfile.TemporaryDirectory(prefix='rag-tls-') as directory:
            work = Path(directory)
            ssl = OpenSSL(args.openssl, work)
            ca_key, ca_cert = out / 'ca/ca.key', out / 'files/internal-ca.crt'
            hosts = (args.api_host, 'gateway', 'retrieval')
            if not stage.exists(ca_cert):
                _new_ca(ssl, work / 'ca.key.new', work / 'ca.crt.new', hosts)
                put(ca_key, (work / 'ca.key.new').read_bytes())
                put(ca_cert, (work / 'ca.crt.new').read_bytes())
            (work / 'signing.key').write_bytes(stage.read(ca_key))
            (work / 'signing.crt').write_bytes(stage.read(ca_cert))
            for name, host in zip(('api', 'gateway', 'retrieval'), hosts, strict=True):
                cert, key = out / f'files/{name}-tls.crt', out / f'files/{name}-tls.key'
                if stage.exists(cert):
                    if not _covers(ssl, cert, host) or not _pair_matches(ssl, cert, key) or not _issued_by(ssl, cert, ca_cert) or not _valid_for(ssl, cert, 86400):
                        raise Refusal('certificate invalid or expires within one day; provision replacement TLS files')
                else:
                    _issue_leaf(ssl, host=host, ca_key=work / 'signing.key', ca_cert=work / 'signing.crt', key_out=work / 'leaf.new.key', cert_out=work / 'leaf.new.crt')
                    put(cert, (work / 'leaf.new.crt').read_bytes())
                    put(key, (work / 'leaf.new.key').read_bytes())
        if not args.no_bench:
            put(out / 'bench/ca.crt', stage.read(out / 'files/internal-ca.crt'))
        put(state_path, (json.dumps(identity, sort_keys=True) + '\n').encode())
        stage.commit()
        report.flush()
        if args.final and not modal.read_bytes().strip():
            print('pending: university Modal runtime token', file=sys.stderr)
            return EXIT_PENDING
        return EXIT_OK
    except (Refusal, ValueError, OSError, KeyError, TypeError):
        print('refused: invalid or unsafe secrets configuration; no staged files written', file=sys.stderr)
        return EXIT_REFUSED
    finally:
        os.umask(mask)


if __name__ == '__main__':
    raise SystemExit(main())
