"""No-network/no-secret extraction process for bounded, job-scoped PDFs."""
from __future__ import annotations

import hashlib
import json
import os
import re
import resource
import subprocess
import sys
import time
from pathlib import Path

from pypdf import PdfReader

INPUT = Path('/var/lib/rag-sandbox/input')
OUTPUT = Path('/var/lib/rag-sandbox/output')
NAME = re.compile(r'[a-f0-9-]{36}\.pdf')


def extract(source, destination):
    if source.is_symlink() or not source.is_file() or source.stat().st_size > 26_214_400:
        raise ValueError('source_refused')
    raw = source.read_bytes()
    reader = PdfReader(source, strict=True)
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 200:
        raise ValueError('pdf_refused')
    chunks = []
    for page in reader.pages:
        text = page.extract_text() or ''
        if len(text.encode()) > 262144:
            raise ValueError('page_size_refused')
        current = ''
        for character in text:
            if len((current + character).encode()) > 500:
                chunks.append(current)
                current = ''
            current += character
        if current.strip():
            chunks.append(current)
        if len(chunks) > 1000:
            raise ValueError('chunk_count_refused')
    if not chunks:
        raise ValueError('text_unavailable')
    result = {'source_digest': hashlib.sha256(raw).hexdigest(), 'chunks': chunks}
    temporary = destination.with_suffix('.part')
    with temporary.open('x', encoding='utf-8') as stream:
        os.chmod(temporary, 0o600)
        json.dump(result, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, destination)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == '--extract':
        name = sys.argv[2]
        if not NAME.fullmatch(name):
            raise SystemExit(2)
        resource.setrlimit(resource.RLIMIT_CPU, (30, 31))
        resource.setrlimit(resource.RLIMIT_AS, (1_500_000_000, 1_500_000_000))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        try:
            extract(INPUT / name, OUTPUT / (name.removesuffix('.pdf') + '.json'))
        except Exception:  # noqa: BLE001 -- extraction content/errors never leave the child
            raise SystemExit(2) from None
        return
    while True:
        for source in sorted(INPUT.glob('*.pdf'))[:25]:
            destination = OUTPUT / (source.stem + '.json')
            if NAME.fullmatch(source.name) and not destination.exists():
                try:
                    result = subprocess.run([sys.executable, '-m', 'scr.stores.library.sandbox', '--extract', source.name],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=35, check=False, env={'PATH': os.defpath, 'PYTHONPATH': '/app'})
                    refused = result.returncode != 0
                except subprocess.TimeoutExpired:
                    refused = True
                if refused and not destination.exists():
                    with destination.open('x') as stream:
                        os.chmod(destination, 0o600)
                        json.dump({'error': 'extraction_refused'}, stream)
        time.sleep(1)


if __name__ == '__main__':
    main()
