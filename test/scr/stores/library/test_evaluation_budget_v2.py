import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway.config import GatewaySettings
from scr.stores.library.evaluation_budget import BudgetRefused, approved_allocation, reserve_allocation_call
from test.scr.gpu_modal.gateway.wire_helpers import create_app_with_permits as create_app
from test.scr.gpu_modal.gateway.wire_helpers import inference_body

POLICY='a'*64

def allocation(tmp_path,**changes):
    now=datetime.now(timezone.utc)
    value={'version':2,'allocation_id':'test-only-not-real-approval','approval':'explicitly-approved','policy_digest':POLICY,'historical_ledger_sha256':'b'*64,'starts_at':(now-timedelta(seconds=1)).isoformat(),'expires_at':(now+timedelta(hours=1)).isoformat(),'limits':{'answer':3,'auxiliary':0,'embedding':3,'rerank':3},'estimated_micro_usd_per_call':{'answer':100,'auxiliary':100,'embedding':10,'rerank':10},'max_estimated_micro_usd':1000,'auxiliary_key_ids':[]}
    history=tmp_path/'historical-v1.json';history.write_text(json.dumps({'version':1,'limit':60,'attempts':[]}));history.chmod(0o600)
    value['historical_ledger_path']=str(history)
    value['historical_ledger_sha256']=hashlib.sha256(history.read_bytes()).hexdigest()
    value.update(changes);path=tmp_path/'approved.json';path.write_text(json.dumps(value));path.chmod(0o600)
    return path


def who_allocation(tmp_path, **changes):
    now = datetime.now(timezone.utc)
    history = tmp_path / 'historical-v1.json'
    history.write_text(json.dumps({'version': 1, 'limit': 60, 'attempts': []}))
    history.chmod(0o600)
    approval = tmp_path / 'who-approval.json'
    approval.write_text(json.dumps({
        'format': 'who-explicit-user-approval-v1',
        'source_sha256': 'c' * 64,
        'limits': {'answer': 4, 'auxiliary': 0, 'embedding': 1200, 'rerank': 4},
        'estimated_micro_usd_per_call': {'answer': 650000, 'auxiliary': 650000, 'embedding': 100000, 'rerank': 200000},
        'max_estimated_micro_usd': 123400000,
        'window_seconds': 7141,
    }))
    approval.chmod(0o600)
    value = {
        'version': 3,
        'allocation_id': 'who-four-questions-explicit-approval',
        'approval': 'explicitly-approved',
        'policy_digest': POLICY,
        'historical_ledger_path': str(history),
        'historical_ledger_sha256': hashlib.sha256(history.read_bytes()).hexdigest(),
        'starts_at': (now - timedelta(seconds=1)).isoformat(),
        'expires_at': (now + timedelta(hours=1, minutes=59)).isoformat(),
        'limits': {'answer': 4, 'auxiliary': 0, 'embedding': 1200, 'rerank': 4},
        'estimated_micro_usd_per_call': {'answer': 650000, 'auxiliary': 650000, 'embedding': 100000, 'rerank': 200000},
        'max_estimated_micro_usd': 123400000,
        'auxiliary_key_ids': [],
        'approval_scope': {
            'kind': 'who-raven-four-questions-20261004',
            'source_sha256': 'c' * 64,
            'approval_record_path': str(approval),
            'approval_sha256': hashlib.sha256(approval.read_bytes()).hexdigest(),
        },
    }
    # A change may be given as a callable, which is resolved against *this*
    # call's ``now``.  A window-relative mutation expressed as a literal
    # timestamp would be frozen at collection time while ``starts_at`` above is
    # computed here, so the window it produces would shrink by however long the
    # run took to reach this test -- making the refusal it is probing depend on
    # wall-clock elapsed time rather than on the mutation.  Callables are never
    # valid JSON allocation values, so this cannot shadow a real one.
    value.update({
        key: change(now) if callable(change) else change
        for key, change in changes.items()
    })
    path = tmp_path / 'who-approved.json'
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return path


def test_atomic_concurrent_limit_and_nonrefundable_duplicate(tmp_path):
    path=allocation(tmp_path)
    def attempt(i):
        try:return reserve_allocation_call(path,category='answer',attempt_id=str(i),policy_digest=POLICY)
        except BudgetRefused:return None
    with ThreadPoolExecutor(max_workers=10) as pool:results=list(pool.map(attempt,range(20)))
    assert sorted(x for x in results if x is not None)==[1,2,3]
    rows=json.loads(path.with_name(path.name+'.ledger.json').read_text())['reservations']
    with pytest.raises(BudgetRefused,match='already reserved'):
        reserve_allocation_call(path,category='embedding',attempt_id=rows[0]['attempt_id'],policy_digest=POLICY)


def test_expiry_cost_malformed_and_approval_mismatch(tmp_path):
    path=allocation(tmp_path,max_estimated_micro_usd=100)
    reserve_allocation_call(path,category='answer',attempt_id='one',policy_digest=POLICY)
    with pytest.raises(BudgetRefused,match='cost cap'):
        reserve_allocation_call(path,category='embedding',attempt_id='two',policy_digest=POLICY)
    with pytest.raises(BudgetRefused,match='expired'):
        reserve_allocation_call(path,category='embedding',attempt_id='three',policy_digest=POLICY,now=datetime.now(timezone.utc)+timedelta(hours=2))
    value=json.loads(path.read_text());value['approval']='proposed';path.write_text(json.dumps(value))
    with pytest.raises(BudgetRefused,match='approval'):approved_allocation(path,policy_digest=POLICY)
    value['approval']='explicitly-approved';value['auxiliary_key_ids']=[{}];path.write_text(json.dumps(value))
    with pytest.raises(BudgetRefused,match='principal'):approved_allocation(path,policy_digest=POLICY)


def test_gateway_counts_routes_and_refuses_before_upstream(tmp_path,monkeypatch):
    key='k'*32; keyid=hashlib.sha256(key.encode()).hexdigest()[:12]
    path=allocation(tmp_path,limits={'answer':1,'auxiliary':1,'embedding':1,'rerank':1},auxiliary_key_ids=[keyid])
    monkeypatch.setenv('RAVEN_EVALUATION_BUDGET_V2_ENABLED','true')
    monkeypatch.setenv('RAVEN_EVALUATION_ALLOCATION_PATH',str(path))
    monkeypatch.setenv('RAVEN_EVALUATION_POLICY_DIGEST',POLICY)
    calls=[]
    def upstream(request):
        calls.append((request.method,request.url.path))
        return httpx.Response(200,json={'choices': [{'message': {'content': 'synthetic answer'}}], 'ok':True})
    settings=GatewaySettings(api_key=key,api_keys=(key,),modal_proxy_token='test',medmo_url='https://university--generation.modal.run',embedding_url='http://retrieval:8080',reranker_url='http://retrieval:8080')
    with TestClient(create_app(settings,transport=httpx.MockTransport(upstream))) as client:
        headers={'Authorization':'Bearer '+key}
        assert client.post('/v1/embeddings',headers=headers,json={'input':['one']}).status_code==200
        count=len(calls)
        assert client.post('/v1/embeddings',headers=headers,json={'input':['two']}).status_code==503
        assert len(calls)==count
        assert client.post('/v1/rerank',headers=headers,json={'query':'q','documents':['d']}).status_code==200
        assert client.post('/v1/chat/completions',headers=headers,json=inference_body()).status_code==200
        count=len(calls)
        assert client.post('/v1/chat/completions',headers=headers,json=inference_body()).status_code==503
        assert len(calls)==count
    rows=json.loads(path.with_name(path.name+'.ledger.json').read_text())['reservations']
    assert [row['category'] for row in rows]==['embedding','rerank','auxiliary']


def test_enabled_gateway_refuses_missing_allocation(monkeypatch):
    monkeypatch.setenv('RAVEN_EVALUATION_BUDGET_V2_ENABLED','true')
    monkeypatch.delenv('RAVEN_EVALUATION_ALLOCATION_PATH',raising=False)
    settings=GatewaySettings(api_key='a'*32,api_keys=('a'*32,),modal_proxy_token='test',medmo_url='https://university--generation.modal.run',embedding_url='http://retrieval:8080',reranker_url='http://retrieval:8080')
    with pytest.raises(BudgetRefused):
        with TestClient(create_app(settings)):pass


def test_changed_approval_and_corrupted_ledger_fail_closed(tmp_path):
    path=allocation(tmp_path)
    reserve_allocation_call(path,category='embedding',attempt_id='first',policy_digest=POLICY)
    ledger=path.with_name(path.name+'.ledger.json')
    rows=json.loads(ledger.read_text());rows['reservations'][0]['category']={};ledger.write_text(json.dumps(rows))
    with pytest.raises(BudgetRefused,match='row'):
        reserve_allocation_call(path,category='embedding',attempt_id='next',policy_digest=POLICY)
    data=json.loads(path.read_text());data['allocation_id']='changed';path.write_text(json.dumps(data))
    with pytest.raises(BudgetRefused,match='changed allocation'):
        reserve_allocation_call(path,category='embedding',attempt_id='next',policy_digest=POLICY)


def test_gateway_uncertain_request_consumes_reservation(tmp_path,monkeypatch):
    path=allocation(tmp_path,limits={'answer':1,'auxiliary':0,'embedding':1,'rerank':1})
    for k,v in {'RAVEN_EVALUATION_BUDGET_V2_ENABLED':'true','RAVEN_EVALUATION_ALLOCATION_PATH':str(path),'RAVEN_EVALUATION_POLICY_DIGEST':POLICY}.items():monkeypatch.setenv(k,v)
    calls=[]
    def transport(request):
        calls.append(request)
        raise httpx.ReadTimeout('ambiguous upstream timeout')
    settings=GatewaySettings(api_key='a'*32,api_keys=('a'*32,),modal_proxy_token='test',medmo_url='https://university--generation.modal.run',embedding_url='http://retrieval:8080',reranker_url='http://retrieval:8080')
    with TestClient(create_app(settings,transport=httpx.MockTransport(transport))) as client:
        headers={'Authorization':'Bearer '+'a'*32}
        assert client.post('/v1/embeddings',headers=headers,json={'input':['x']}).status_code==502
        assert client.post('/v1/embeddings',headers=headers,json={'input':['x']}).status_code==503
    assert len(calls)==1
    assert len(json.loads(path.with_name(path.name+'.ledger.json').read_text())['reservations'])==1


def test_historical_ledger_is_bound_and_never_rewritten(tmp_path):
    path=allocation(tmp_path)
    history=tmp_path/'historical-v1.json';before=history.read_bytes()
    reserve_allocation_call(path,category='answer',attempt_id='one',policy_digest=POLICY)
    assert history.read_bytes()==before
    history.write_text(json.dumps({'version':1,'limit':60,'attempts':[{'attempt_id':'changed'}]}))
    with pytest.raises(BudgetRefused,match='historical ledger changed'):
        reserve_allocation_call(path,category='answer',attempt_id='two',policy_digest=POLICY)


def test_versioned_who_envelope_accepts_only_exact_bounded_approval(tmp_path):
    path = who_allocation(tmp_path)
    approved, digest = approved_allocation(path, policy_digest=POLICY)
    assert approved['version'] == 3
    assert len(digest) == 64
    assert reserve_allocation_call(path, category='embedding', attempt_id='who-index-1', policy_digest=POLICY) == 1
    ledger = path.with_name(path.name + '.ledger.json')
    before = ledger.read_bytes()
    changed = json.loads(path.read_text())
    changed['approval_scope']['source_sha256'] = 'd' * 64
    path.write_text(json.dumps(changed))
    with pytest.raises(BudgetRefused, match='does not bind'):
        reserve_allocation_call(path, category='embedding', attempt_id='who-index-2', policy_digest=POLICY)
    assert ledger.read_bytes() == before


@pytest.mark.parametrize('changes, match', [
    ({'limits': {'answer': 4, 'auxiliary': 0, 'embedding': 1201, 'rerank': 4}}, 'category limit'),
    ({'estimated_micro_usd_per_call': {'answer': 650000, 'auxiliary': 650000, 'embedding': 1, 'rerank': 200000}}, 'category bounds'),
    ({'max_estimated_micro_usd': 123399999}, 'cost must exactly'),
    # Resolved at call time by ``who_allocation``, not frozen at collection.
    # ``starts_at`` is ``now - 1s``, so this is a 7202s window against the
    # 7200s v3 cap -- over by exactly 2s, whenever this case happens to run.
    # Frozen at collection it instead lost 1s of that 2s margin per second the
    # run took to get here, and once the window fell to 7200s or less the cap
    # accepted it and a later check refused it with a different message
    # ('WHO approval record does not bind allocation scope', because the window
    # no longer equalled the approval record's 7141s), or at ~60s elapsed the
    # window became exactly 7141s and nothing refused it at all.  Widening the
    # margin would only have made that rarer; the dependence on elapsed time is
    # removed instead.
    ({'expires_at': lambda now: (now + timedelta(hours=2, seconds=1)).isoformat()}, 'inactive or expired'),
    ({'approval_scope': {'kind': 'other', 'source_sha256': 'c' * 64, 'approval_record_path': '/tmp/missing', 'approval_sha256': 'c' * 64}}, 'scope'),
])
def test_versioned_who_envelope_refuses_mutated_or_unbounded_scope(tmp_path, changes, match):
    path = who_allocation(tmp_path, **changes)
    with pytest.raises(BudgetRefused, match=match):
        approved_allocation(path, policy_digest=POLICY)


def test_v2_limits_remain_strict_after_who_envelope_support(tmp_path):
    path = allocation(tmp_path, limits={'answer': 4, 'auxiliary': 0, 'embedding': 101, 'rerank': 4}, max_estimated_micro_usd=10_000_001)
    with pytest.raises(BudgetRefused, match='category limit'):
        approved_allocation(path, policy_digest=POLICY)


def test_versioned_who_envelope_rejects_approval_bytes_that_do_not_bind_source_or_caps(tmp_path):
    path = who_allocation(tmp_path)
    scope = json.loads(path.read_text())['approval_scope']
    approval_path = Path(scope['approval_record_path'])
    approval = json.loads(approval_path.read_text())
    approval['source_sha256'] = 'd' * 64
    approval_path.write_text(json.dumps(approval))
    approval_path.chmod(0o600)
    changed = json.loads(path.read_text())
    changed['approval_scope']['approval_sha256'] = hashlib.sha256(approval_path.read_bytes()).hexdigest()
    path.write_text(json.dumps(changed)); path.chmod(0o600)
    with pytest.raises(BudgetRefused, match='does not bind'):
        approved_allocation(path, policy_digest=POLICY)


def test_versioned_who_envelope_preserves_approved_provenance_fields(tmp_path):
    path = who_allocation(tmp_path)
    scope = json.loads(path.read_text())['approval_scope']
    approval_path = Path(scope['approval_record_path'])
    approval = json.loads(approval_path.read_text())
    approval['prior_round'] = {'reservation_count': 54}
    approval_path.write_text(json.dumps(approval)); approval_path.chmod(0o600)
    allocation_data = json.loads(path.read_text())
    allocation_data['approval_scope']['approval_sha256'] = hashlib.sha256(approval_path.read_bytes()).hexdigest()
    path.write_text(json.dumps(allocation_data)); path.chmod(0o600)
    assert approved_allocation(path, policy_digest=POLICY)[0]['version'] == 3


def test_control_plane_and_gateway_processes_share_readonly_approval_cap(tmp_path):
    """Separate processes contend on the same writable ledger directory."""
    import subprocess
    import sys
    from pathlib import Path
    path = allocation(tmp_path, limits={'answer': 0, 'auxiliary': 0, 'embedding': 3, 'rerank': 0})
    path.chmod(0o400)
    approval_bytes = path.read_bytes()
    script = '''
import sys
from pathlib import Path
from scr.stores.library.evaluation_budget import reserve_allocation_call, BudgetRefused
try:
    reserve_allocation_call(Path(sys.argv[1]), category='embedding', attempt_id=sys.argv[2], policy_digest=sys.argv[3])
except BudgetRefused:
    sys.exit(23)
'''
    processes = [subprocess.Popen([sys.executable, '-c', script, str(path), f'process-{i}', POLICY],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) for i in range(8)]
    try:
        results = [process.wait(timeout=20) for process in processes]
        assert sorted(results) == [0, 0, 0, 23, 23, 23, 23, 23]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill(); process.wait(timeout=5)
            if process.stderr is not None:
                process.stderr.close()
    ledger = path.with_name(path.name + '.ledger.json')
    rows = json.loads(ledger.read_bytes())['reservations']
    assert len(rows) == 3 and len({row['attempt_id'] for row in rows}) == 3
    assert path.read_bytes() == approval_bytes
    assert ledger.stat().st_mode & 0o077 == 0
    assert Path(str(ledger) + '.lock').stat().st_mode & 0o077 == 0

# These tests use an approved synthetic university deployment, never a live URL.
from test.scr.gpu_modal.conftest import approved_manifest as approved_manifest  # noqa: E402, F401
