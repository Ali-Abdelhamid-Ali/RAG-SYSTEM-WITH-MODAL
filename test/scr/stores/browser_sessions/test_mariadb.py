"""Requires the explicitly configured disposable schema, never production DB."""
from concurrent.futures import ThreadPoolExecutor
import threading
import pytest
from sqlalchemy import delete,select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.browser_session import BrowserAuthGate,BrowserAuthTransaction,BrowserAuthIdentity,BrowserAuthFamily,BrowserAuthRefresh,BrowserAuthAccess
from scr.stores.browser_sessions.repository import BrowserSessionRepository
from scr.stores.browser_sessions.contracts import BrowserDenied,BrowserIdentity
pytestmark=pytest.mark.non_rag_mariadb
@pytest.fixture
def repo(migrated_native_schema):
    factory=sessionmaker(migrated_native_schema,expire_on_commit=False)
    # Existing harness yields its guarded engine; auth cleanup stays within our new tables.
    with factory.begin() as s:
        gate=s.get(BrowserAuthGate,'login-start');assert gate is not None;gate.count=0;gate.window_start=0
        for cls in (BrowserAuthAccess,BrowserAuthRefresh,BrowserAuthFamily,BrowserAuthIdentity,BrowserAuthTransaction):s.execute(delete(cls))
    return BrowserSessionRepository(factory,seal_key=b'm'*32,scope_hash='a'*64)
def test_mariadb_refresh_race_one_success_one_denial_commits_revocation(repo):
    r=repo.create_family(BrowserIdentity('https://fixture.invalid','sub-a','student-a'));barrier=threading.Barrier(2)
    def rotate():
        barrier.wait()
        try:return repo.rotate(r)
        except BrowserDenied:return None
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:rotate(),range(2)))
    grants=[x for x in results if x is not None]
    assert len(grants)==1
    with pytest.raises(BrowserDenied):repo.access_identity(grants[0].access.access_token)
def test_mariadb_logout_and_refresh_cannot_resurrect_family(repo):
    refresh=repo.create_family(BrowserIdentity('https://fixture.invalid','sub-a','student-a'));family=repo.refresh_identity(refresh);barrier=threading.Barrier(2)
    def rotate():
        barrier.wait()
        try:return repo.rotate(refresh)
        except BrowserDenied:return None
    def logout():barrier.wait();repo.revoke_family(family.id)
    with ThreadPoolExecutor(max_workers=2) as pool:
        future=pool.submit(rotate);other=pool.submit(logout);grant=future.result();other.result()
    if grant is not None:
        with pytest.raises(BrowserDenied):repo.access_identity(grant.access.access_token)
    with pytest.raises(BrowserDenied):repo.refresh_identity(refresh)
def test_mariadb_state_claim_race_exactly_once(repo):
    state,_=repo.new_transaction();barrier=threading.Barrier(2)
    def claim():
        barrier.wait()
        try:return repo.claim_transaction(state,state)
        except BrowserDenied:return None
    with ThreadPoolExecutor(max_workers=2) as pool:values=list(pool.map(lambda _:claim(),range(2)))
    assert len([x for x in values if x is not None])==1
