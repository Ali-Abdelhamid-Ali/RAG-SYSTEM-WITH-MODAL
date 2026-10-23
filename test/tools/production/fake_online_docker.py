"""Offline Docker transport for online DR tests, including real shell helpers.

The daemon rejects every service lifecycle operation. Store changes use a
durable operation number, so tests can simulate same-count ABA index writes.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path


def main():
    args = sys.argv[1:]
    path = Path(os.environ['ONLINE_DAEMON'])
    state = json.loads(path.read_text())
    with Path(os.environ['ONLINE_CALLS']).open('a') as stream:
        stream.write(json.dumps(args) + '\n')
    if state.get('drill_checkout'):
        checkout = Path(state['drill_checkout'])
        sys.path.insert(0, str(checkout))
        if args[0] == 'run' and '--network' in args and args[args.index('--network') + 1] == 'none':
            # Execute the real image import/migration preflight in a fresh
            # interpreter, mapping only container paths to the synthetic image.
            probe = args[-1].replace('/app/', str(checkout) + '/').replace(
                '/run/reencrypt.py', str(checkout / 'tools/production/reencrypt.py'))
            env = {**os.environ, 'PYTHONPATH': str(checkout), 'PYTHONDONTWRITEBYTECODE': '1'}
            return subprocess.run([sys.executable, '-c', probe], cwd=checkout, env=env, check=False).returncode
        if args[:1] == ['compose']:
            project = args[args.index('-p') + 1]
            assert project.startswith('rag-dr-')
            config = json.loads(Path(args[args.index('-f') + 1]).read_text())
            assert config['name'] == project and config['networks']['isolated']['internal']
            if 'run' in args:
                from infrastructure.production import dr
                service = config['services']['mediated-writer']
                mounts = {m['target']: Path(m['source']) for m in service['volumes']}
                if '--restore-reconcile' in args or 'attest' in args:
                    proof = {**dr.journal_state(mounts['/run/rag-dr']), 'format': dr.READINESS_FORMAT,
                             'schema_revision': dr.SCHEMA_REVISION,
                             'reconciled': True, 'writers_drained': True, 'readback_verified': True,
                             'pins': {key: hashlib.sha256((mounts['/run/config'] / name).read_bytes()).hexdigest()
                                      for key, name in [('ASSISTANT_PIN_MANIFEST_FILE', 'pins.json'),
                                                        ('ASSISTANT_RETRIEVAL_MANIFEST_FILE', 'retrieval.json')]}}
                    print(json.dumps(proof))
                else:
                    print(json.dumps({'ciphertext_coverage': True, 'changed': 0 if '--verify-only' in args else 1}))
                return 0
            if any(word in args for word in ('up', 'down', 'ps')):
                return 0
        if args[:1] in (['ps'], ['network']):
            return 0
    if any(word in args for word in ('stop', 'start', 'restart', 'recreate', 'up', 'down')):
        raise SystemExit('forbidden service lifecycle')
    if args[:2] == ['volume', 'inspect']:
        return 0 if args[2] in state['volumes'] else 1
    if args[0] == 'run':
        volume = args[args.index('-v') + 1].split(':')[0]
        files = {name: base64.b64decode(value) for name, value in state['volumes'][volume].items()}
        if 'tar' in args:
            target = io.BytesIO()
            with tarfile.open(fileobj=target, mode='w:gz') as archive:
                for name, data in files.items():
                    info = tarfile.TarInfo('./' + name)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            sys.stdout.buffer.write(target.getvalue())
        else:
            for name, data in files.items():
                print(hashlib.sha256(data).hexdigest() + '  ./' + name)
        return 0
    if 'exec' in args:
        if 'mariadb-rag' in args:
            sql = sys.stdin.buffer.read()
            script = args[-1]
            if 'mariadb-dump' in script:
                sys.stdout.buffer.write(gzip.decompress(base64.b64decode(state['dump'])))
                state['dumps'] = state.get('dumps', 0) + 1
            elif b'FROM information_schema.columns' in sql:
                for table, columns in state['columns'].items():
                    for column in columns:
                        print(table + '\t' + column)
            elif b'START TRANSACTION' in sql:
                state['checks'] = state.get('checks', 0) + 1
                print('head\t20261023_permit_window\nengine\trag_writer_slots\t' + state.get('engine', 'InnoDB'))
                print('busy\t' + str(state.get('busy', 0)))
                if state.get('churn') and state['checks'] % 2 == 0:
                    state['operation'] = state.get('operation', 0) + 1
                print('slot\top-' + str(state.get('operation', 0)) + '\tcompleted\t1')
            elif b'SELECT 1' in sql:
                print('1')
            elif sql.startswith(b'SELECT version_num'):
                print('20261023_permit_window')
            elif sql.startswith(b'SELECT '):
                # Fake load/readback counts; actual AES migration uses SQLite
                # in the sibling regression suite.
                for table, count in state['tables'].items():
                    print(table + '\t' + str(count))
            else:
                state['loaded'] = True
        elif 'qdrant-http' in args:
            i = args.index('qdrant-http')
            method, route = args[i + 1:i + 3]
            if route == '/collections':
                result = {'collections': [{'name': 'c1'}]}
            elif '/points/count' in route:
                result = {'count': 2}
            elif method == 'POST' and '/snapshots' in route:
                payload = b'SYNTHETIC-SNAPSHOT'
                result = {'name': 'fixture.snapshot', 'checksum': hashlib.sha256(payload).hexdigest()}
                state['snapshots'] = state.get('snapshots', 0) + 1
            else:
                result = True
            body = json.dumps({'result': result, 'status': 'ok'}).encode()
            sys.stdout.buffer.write(b'HTTP/1.0 200 OK\r\nContent-Length: ' + str(len(body)).encode() + b'\r\n\r\n' + body)
        elif 'read-snapshot' in args:
            sys.stdout.buffer.write(b'SYNTHETIC-SNAPSHOT')
        elif 'write-snapshot' in args:
            sys.stdin.buffer.read()
            print('/qdrant/snapshots/rag-restore/c1.snapshot')
        else:
            raise SystemExit('unknown exec')
        path.write_text(json.dumps(state))
        return 0
    raise SystemExit('unknown Docker operation')


if __name__ == '__main__':
    raise SystemExit(main())
