#!/usr/bin/env python3
"""Fail closed on unsafe bind or unapplied external tombstones, then exec."""
from __future__ import annotations

import hashlib
import json
import os
import sys
from ipaddress import ip_address, ip_network
from pathlib import Path


def check(directory=Path('/run/rag-dr'), bind=None):
    if bind is not None and ip_address(bind) not in ip_network('100.64.0.0/10'):
        raise ValueError('API bind must be a tailnet IPv4 address')
    journal = directory / 'tombstones.jsonl'
    marker = directory / 'readers-ready.json'
    if journal.is_symlink() or marker.is_symlink():
        raise ValueError('invalid DR state')
    raw = journal.read_bytes()
    state = json.loads(marker.read_text())
    if state != {'journal_sha256': hashlib.sha256(raw).hexdigest(), 'sequence': len(raw.splitlines())}:
        raise ValueError('external tombstones must be replayed before startup')


def main():
    try:
        check(bind=os.environ.get('RAG_API_BIND_IP'))
    except (OSError, ValueError, TypeError):
        sys.exit('startup refused: tailnet bind or tombstone state invalid')
    os.execvp(sys.argv[1], sys.argv[1:])


if __name__ == '__main__':
    main()
