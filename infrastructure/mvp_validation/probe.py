"""Real disposable service probes; execute only with docker compose run."""
import concurrent.futures
import json
import sys
import time
from pathlib import Path
import httpx
import redis
from sqlalchemy import create_engine, text
from qdrant_client import QdrantClient, models

mode = sys.argv[1]
engine = create_engine(json.loads(Path('/state/mariadb.json').read_text())['url'])
r = redis.Redis(host='redis', socket_timeout=3, decode_responses=True)
q = QdrantClient(url='http://qdrant:6333', timeout=10)
results = []
def check(name, fn):
    start = time.monotonic()
    try:
        detail = fn()
        results.append({'scenario': name, 'status': 'PASS', 'seconds': round(time.monotonic()-start, 3), 'detail': detail})
    except Exception as e:
        results.append({'scenario': name, 'status': 'FAIL', 'error': f'{type(e).__name__}: {e}'})

def seed():
    with engine.begin() as c:
        c.execute(text('CREATE TABLE IF NOT EXISTS compose_persistence_probe (id INT PRIMARY KEY, value VARCHAR(100))'))
        c.execute(text("REPLACE INTO compose_persistence_probe VALUES (1, 'durable')"))
    r.set('compose:durable', 'durable')
    if not q.collection_exists('compose_probe'):
        q.create_collection('compose_probe', vectors_config=models.VectorParams(size=3, distance=models.Distance.COSINE))
    q.upsert('compose_probe', points=[models.PointStruct(id=1, vector=[1., 0., 0.], payload={'owner':'student-a'}), models.PointStruct(id=2, vector=[0., 1., 0.], payload={'owner':'student-b'})], wait=True)
    return 'SQL row, Redis AOF key and Qdrant points persisted'

def read():
    with engine.connect() as c:
        assert c.execute(text('SELECT value FROM compose_persistence_probe WHERE id=1')).scalar_one() == 'durable'
    assert r.get('compose:durable') == 'durable'
    assert len(q.retrieve('compose_probe', [1,2])) == 2
    return 'All three stores retained data'

def atomic():
    r.delete('compose:nonce')
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        outcomes = list(pool.map(lambda _: r.set('compose:nonce','claimed', nx=True, ex=120), range(100)))
    assert sum(bool(x) for x in outcomes) == 1
    return '100 concurrent NX claims; exactly one winner'

def search():
    result = q.search('compose_probe', query_vector=[1.,0.,0.], query_filter=models.Filter(must=[models.FieldCondition(key='owner',match=models.MatchValue(value='student-b'))]), limit=10)
    assert [p.id for p in result] == [2]
    return 'Real Qdrant filter excluded student-a (infrastructure-level only)'

def rollback():
    with engine.connect() as c:
        tx = c.begin()
        c.execute(text("UPDATE compose_persistence_probe SET value='uncommitted' WHERE id=1"))
        tx.rollback()
        assert c.execute(text('SELECT value FROM compose_persistence_probe WHERE id=1')).scalar_one()=='durable'
    return 'Uncommitted SQL write rolled back'

if mode == 'seed':
    check('seed-persistence', seed)
    check('redis-concurrent-claim', atomic)
    check('qdrant-filter-isolation', search)
    check('mariadb-rollback', rollback)
else:
    check(mode+'-persistence', read)
    check(mode+'-qdrant-query', search)
path = Path('/reports') / (mode+'.json')
path.write_text(json.dumps(results, indent=2))
print(json.dumps(results, indent=2))
raise SystemExit(any(x['status']=='FAIL' for x in results))
