#!/usr/bin/env python3
"""Generate tokens only for existing enabled dev_static student identities."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[3]
SUITE = ROOT / 'tools/load/k6'

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--count', type=int, required=True)
    p.add_argument('--identities', type=Path, default=ROOT / '.cache/local-backend/dev-identities.json')
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    try:
        u = urlsplit(os.environ.get('BASE_URL', 'http://127.0.0.1:18080'))
        if u.scheme not in ('http', 'https') or u.hostname not in ('localhost', '127.0.0.1') or u.username or u.password or u.query or u.fragment:
            raise ValueError('BASE_URL must be localhost or 127.0.0.1')
        _ = u.port
        out = args.output.resolve()
        if not out.is_relative_to(SUITE.resolve()):
            raise ValueError('output must be under tools/load/k6')
        if args.count < 1:
            raise ValueError('count must be positive')
        identities = json.loads(args.identities.read_text())['users']
        users = [name for name, data in identities.items() if data.get('enabled') and data.get('has_student_record')]
        if len(users) < args.count:
            raise ValueError(f'need {args.count} enabled student identities; found {len(users)}')
        tokens = []
        for user in users[:args.count]:
            result = subprocess.run([sys.executable, str(ROOT / 'tools/dev/local_backend.py'), 'token', '--user', user], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, check=True)
            value = result.stdout.strip()
            if not value or '\n' in value:
                raise ValueError('token command returned invalid output')
            tokens.append(value)
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write('\n'.join(tokens) + '\n')
        print(f'Wrote {len(tokens)} tokens to {out} (mode 0600)')
        return 0
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as e:
        print(f'make_tokens: {e}', file=sys.stderr)
        return 2

if __name__ == '__main__':
    sys.exit(main())
