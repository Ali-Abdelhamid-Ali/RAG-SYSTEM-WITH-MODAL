"""Local/shadow backups only. No production endpoint or student data is accepted."""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


def database_backup(destination: Path) -> None:
    import pymysql
    url = urlsplit(os.environ['DATABASE_URL'])
    if url.hostname != 'mariadb-rag' or url.path != '/rag_assistant':
        raise ValueError('local database required')
    connection = pymysql.connect(host=url.hostname, user=url.username, password=url.password,
                                 database='rag_assistant', charset='utf8mb4', autocommit=False,
                                 cursorclass=pymysql.cursors.SSCursor)
    try:
        with connection.cursor() as cursor, gzip.open(destination, 'wt') as output:
            cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            cursor.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT')
            cursor.execute('SHOW FULL TABLES WHERE Table_type = %s', ('BASE TABLE',))
            tables = [row[0] for row in cursor.fetchall()]
            output.write('SET FOREIGN_KEY_CHECKS=0;\n')
            for table in tables:
                identifier = '`' + table.replace('`', '``') + '`'
                cursor.execute('SHOW CREATE TABLE ' + identifier)
                definition=cursor.fetchone()[1]
                cursor.fetchall()  # consume SHOW CREATE before the streaming SELECT
                output.write(definition + ';\n')
                cursor.execute('SELECT * FROM ' + identifier)
                while rows := cursor.fetchmany(256):
                    for row in rows:
                        values = ','.join(connection.literal(value) for value in row)
                        output.write('INSERT INTO ' + identifier + ' VALUES (' + values + ');\n')
            output.write('SET FOREIGN_KEY_CHECKS=1;\n')
    finally:
        connection.rollback()
        connection.close()


def qdrant_backup(directory: Path, stamp: str) -> None:
    headers = {'api-key': os.environ['QDRANT_API_KEY']}
    base = 'http://qdrant:6333'
    def request(path, method='GET'):
        return urlopen(Request(base + path, headers=headers, method=method), timeout=300)
    from urllib.parse import quote
    with request('/collections') as response:
        collections = json.load(response)['result']['collections']
    for collection in collections:
        name = collection['name']
        encoded = quote(name, safe='')
        with request('/collections/' + encoded + '/snapshots', 'POST') as response:
            snapshot = json.load(response)['result']['name']
        # Filename never uses raw remote names.
        import hashlib
        target = directory / (hashlib.sha256(name.encode()).hexdigest()[:16] + '.snapshot')
        endpoint = '/collections/' + encoded + '/snapshots/' + quote(snapshot, safe='')
        with request(endpoint) as source, target.open('wb') as output:
            import shutil
            shutil.copyfileobj(source, output)
        with request(endpoint, 'DELETE'):
            pass
    (directory / 'manifest.json').write_text(json.dumps({'timestamp': stamp, 'collections': collections}))


def main() -> int:
    import shutil
    mode = sys.argv[1]
    root = Path('/backups') / mode
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    temporary = root / ('.' + stamp)
    temporary.mkdir(mode=0o700)
    try:
        if mode == 'mariadb':
            database_backup(temporary / 'database.sql.gz')
        elif mode == 'qdrant':
            qdrant_backup(temporary, stamp)
        else:
            raise ValueError('unknown backup type')
        temporary.rename(root / stamp)
        # Bounded local disk: keep last two successful copies; incomplete copies never count.
        for previous in sorted(p for p in root.iterdir() if not p.name.startswith('.'))[:-2]:
            shutil.rmtree(previous)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        print('BACKUP FAILED: inspect storage and endpoint health; credentials suppressed', file=sys.stderr)
        return 1
    print('BACKUP COMPLETE')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
