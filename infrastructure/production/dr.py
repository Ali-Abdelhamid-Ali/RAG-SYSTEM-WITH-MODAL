#!/usr/bin/env python3
"""Encrypted backup envelope, bounded retention, and restore fencing (stdlib + openssl).

AES-256-CBC with random salt/PBKDF2 and encrypt-then-HMAC-SHA256. Verify MAC
before decrypting. Independent 64-byte random backup key, never in argv/logs.
Plaintext exists only in a private operator-provisioned encrypted/tmpfs scratch.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

FORMAT = b'RAG-DR/2\n'
NAME = re.compile(r'^[0-9]{8}T[0-9]{6}Z$')


def private_file(path: Path):
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode) or path.stat().st_mode & 0o077:
        raise ValueError('unsafe private file')
    return path.read_bytes()


def backup_key(path: Path):
    key = private_file(path).strip()
    if not re.fullmatch(b'[0-9a-f]{128}', key):
        raise ValueError('invalid backup key')
    return key


def mac_file(path: Path, key: bytes):
    mac = hmac.new(hashlib.sha256(b'RAG-DR-MAC\0' + key).digest(), FORMAT, hashlib.sha256)
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            mac.update(block)
    return mac.hexdigest()


def crypt(source, target, key_path, *, decrypt=False):
    command = ['openssl', 'enc', '-aes-256-cbc', '-pbkdf2', '-iter', '200000', '-md', 'sha256', '-pass', 'file:' + str(key_path), '-in', str(source), '-out', str(target)]
    if decrypt:
        command.append('-d')
    if subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode:
        raise ValueError('backup encryption operation failed')
    target.chmod(0o600)


def seal(source: Path, target: Path, key_path: Path):
    key = backup_key(key_path)
    target.mkdir(mode=0o700)
    archive = source / '.archive.tar'
    try:
        with tarfile.open(archive, 'w') as tar:
            for child in sorted(source.iterdir()):
                if child != archive:
                    tar.add(child, arcname=child.name, recursive=True)
        encrypted = target / 'payload.enc'
        crypt(archive, encrypted, key_path)
        (target / 'envelope.json').write_text(json.dumps({'format': FORMAT.decode().strip(), 'mac': mac_file(encrypted, key)}, sort_keys=True) + '\n')
        (target / 'envelope.json').chmod(0o600)
    finally:
        archive.unlink(missing_ok=True)


def unseal(source: Path, target: Path, key_path: Path):
    key = backup_key(key_path)
    if source.is_symlink() or {p.name for p in source.iterdir()} != {'payload.enc', 'envelope.json'}:
        raise ValueError('plaintext or unexpected backup files refused')
    envelope = json.loads(private_file(source / 'envelope.json'))
    encrypted = source / 'payload.enc'
    if encrypted.is_symlink() or envelope.get('format') != FORMAT.decode().strip() or not hmac.compare_digest(str(envelope.get('mac', '')), mac_file(encrypted, key)):
        raise ValueError('backup authentication failed')
    target.mkdir(mode=0o700)
    archive = target / '.archive.tar'
    try:
        crypt(encrypted, archive, key_path, decrypt=True)
        with tarfile.open(archive, 'r') as tar:
            members = tar.getmembers()
            for member in members:
                path = Path(member.name)
                if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()):
                    raise ValueError('unsafe backup archive')
            if len({m.name for m in members}) != len(members):
                raise ValueError('duplicate backup archive member')
            for member in members:
                destination = target / member.name
                if member.isdir():
                    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    with tar.extractfile(member) as source_file, destination.open('xb') as output:
                        shutil.copyfileobj(source_file, output, 1024 * 1024)
                    destination.chmod(0o600)
    finally:
        archive.unlink(missing_ok=True)


def prune(root: Path, keep: int, days=30):
    if root.is_symlink() or not root.is_dir() or not 1 <= keep <= 9999 or not 1 <= days <= 30:
        raise ValueError('invalid retention settings')
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    candidates = []
    for entry in sorted(root.iterdir()):
        if not NAME.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        if not (entry / 'envelope.json').is_file() or not (entry / 'payload.enc').is_file():
            continue
        created = datetime.strptime(entry.name, '%Y%m%dT%H%M%SZ').replace(tzinfo=timezone.utc)
        if created < cutoff:
            shutil.rmtree(entry)  # Labels never override the derivative retention deadline.
        else:
            candidates.append(entry)
    for entry in candidates[:-keep]:
        shutil.rmtree(entry)


def journal_state(directory: Path):
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError('external tombstone directory required')
    journal = directory / 'tombstones.jsonl'
    raw = private_file(journal)
    sequence = 0
    for line in raw.splitlines():
        record = json.loads(line)
        if type(record.get('sequence')) is not int or record['sequence'] != sequence + 1:
            raise ValueError('tombstone journal sequence gap')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', record.get('resource_ref', '')):
            raise ValueError('invalid pseudonymous tombstone')
        sequence += 1
    return {'journal_sha256': hashlib.sha256(raw).hexdigest(), 'sequence': sequence}


def fence(directory: Path):
    state = journal_state(directory)
    (directory / 'readers-ready.json').unlink(missing_ok=True)
    return state


def approve(directory: Path, receipt: Path):
    state = journal_state(directory)
    value = json.loads(private_file(receipt))
    if any(value.get(k) != v for k, v in state.items()) or any(value.get(k) is not True for k in ('reconciled', 'writers_drained', 'readback_verified')):
        raise ValueError('tombstone replay receipt invalid')
    # Atomic marker stays outside the rollback set. No restore starts services.
    descriptor, temporary = tempfile.mkstemp(dir=directory, prefix='.ready-')
    with os.fdopen(descriptor, 'w') as stream:
        json.dump(state, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, directory / 'readers-ready.json')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['seal', 'unseal', 'prune', 'fence', 'approve'])
    parser.add_argument('paths', nargs='+')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action in {'seal', 'unseal'}:
            globals()[args.action](*(Path(p) for p in args.paths))
        elif args.action == 'prune':
            prune(Path(args.paths[0]), int(args.paths[1]), int(os.environ.get('RAG_BACKUP_RETENTION_DAYS', '30')))
        elif args.action == 'fence':
            fence(Path(args.paths[0]))
        else:
            approve(*(Path(p) for p in args.paths))
    except (ValueError, OSError, KeyError, TypeError, tarfile.TarError, json.JSONDecodeError):
        parser.exit(1, 'DR operation refused; no readers may start\n')


if __name__ == '__main__':
    main()
