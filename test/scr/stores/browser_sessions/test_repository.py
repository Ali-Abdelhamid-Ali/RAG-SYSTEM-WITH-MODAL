from pathlib import Path
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from scr.DB.models.base import Base
from scr.DB.models.browser_session import BrowserAuthGate, BrowserAuthTransaction, BrowserAuthIdentity, BrowserAuthFamily, BrowserAuthRefresh, BrowserAuthAccess
from scr.stores.browser_sessions.repository import BrowserSessionRepository
from scr.stores.browser_sessions.contracts import BrowserDenied, BrowserIdentity, BrowserRateLimited
TABLES=[c.__table__ for c in (BrowserAuthTransaction,BrowserAuthIdentity,BrowserAuthFamily,BrowserAuthRefresh,BrowserAuthAccess,BrowserAuthGate)]
@pytest.fixture
def auth(tmp_path):
    engine=create_engine('sqlite:///'+str(tmp_path/'owned-auth.sqlite'))
    Base.metadata.create_all(engine,tables=TABLES)
    factory=sessionmaker(engine,expire_on_commit=False)
    with factory.begin() as s:s.add(BrowserAuthGate(id='login-start',window_start=0,count=0))
    clock=[1700000000]
    repo=BrowserSessionRepository(factory,seal_key=b'x'*32,scope_hash='a'*64,clock=lambda:clock[0])
    yield repo,factory,clock
    engine.dispose()
def identity(owner='student-a'):return BrowserIdentity('https://campus.invalid','native-sub-'+owner,owner)
def test_pkce_state_single_use_encrypted_and_survives_new_repository(auth):
    repo,factory,clock=auth;state,challenge=repo.new_transaction()
    with factory() as s:
        row=s.scalar(select(BrowserAuthTransaction));blob=row.sealed_verifier
        assert state not in repr(row.__dict__) and len(blob)>43
    second=BrowserSessionRepository(factory,seal_key=b'x'*32,scope_hash='a'*64,clock=lambda:clock[0])
    verifier=second.claim_transaction(state,state)
    import base64,hashlib
    assert challenge==base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    assert verifier.encode() not in blob
    with pytest.raises(BrowserDenied):repo.claim_transaction(state,state)
    repo.finish_transaction(state,True)
    with pytest.raises(BrowserDenied):repo.finish_transaction(state,True)
def test_wrong_cookie_expiry_scope_and_key_fail_closed(auth):
    repo,factory,clock=auth;state,_=repo.new_transaction()
    with pytest.raises(BrowserDenied):repo.claim_transaction(state,'other')
    changed=BrowserSessionRepository(factory,seal_key=b'x'*32,scope_hash='b'*64,clock=lambda:clock[0])
    with pytest.raises(BrowserDenied):changed.claim_transaction(state,state)
    clock[0]+=301
    with pytest.raises(BrowserDenied):repo.claim_transaction(state,state)
def test_refresh_rotation_replay_commits_family_revocation(auth):
    repo,factory,clock=auth;refresh=repo.create_family(identity());grant=repo.mint_access(refresh);rotated=repo.rotate(refresh)
    assert rotated.refresh_token!=refresh
    assert repo.access_identity(grant.access_token).identity.owner_user_id=='student-a'
    with pytest.raises(BrowserDenied):repo.rotate(refresh)
    with pytest.raises(BrowserDenied):repo.access_identity(rotated.access.access_token)
    with pytest.raises(BrowserDenied):repo.refresh_identity(rotated.refresh_token)
    with factory() as s:assert s.scalar(select(BrowserAuthFamily)).revoked
def test_logout_via_rotated_cookie_revokes_new_access(auth):
    repo,_,_=auth;old=repo.create_family(identity());rotated=repo.rotate(old);family=repo.family_for_logout(old)
    repo.validate_csrf(family,repo.csrf(family));repo.revoke_family(family.id)
    with pytest.raises(BrowserDenied):repo.access_identity(rotated.access.access_token)
    repo.revoke_family(family.id)
def test_tokens_not_plaintext_in_database_and_session_survives_restart(auth):
    repo,factory,clock=auth;refresh=repo.create_family(identity());grant=repo.mint_access(refresh)
    with factory() as s:
        payload=str([r.__dict__ for t in (BrowserAuthRefresh,BrowserAuthAccess,BrowserAuthFamily) for r in s.scalars(select(t))])
        assert refresh not in payload and grant.access_token not in payload
    restarted=BrowserSessionRepository(factory,seal_key=b'x'*32,scope_hash='a'*64,clock=lambda:clock[0])
    assert restarted.access_identity(grant.access_token)==grant.family
    clock[0]+=121
    with pytest.raises(BrowserDenied):restarted.access_identity(grant.access_token)
def test_identity_binding_conflict_and_csrf(auth):
    repo,_,_=auth;refresh=repo.create_family(identity());family=repo.refresh_identity(refresh)
    with pytest.raises(BrowserDenied):repo.create_family(BrowserIdentity('https://campus.invalid','native-sub-student-a','student-b'))
    with pytest.raises(BrowserDenied):repo.create_family(BrowserIdentity('https://campus.invalid','other-sub','student-a'))
    with pytest.raises(BrowserDenied):repo.validate_csrf(family,'wrong')
def test_global_login_rate_is_shared_across_repository_instances(auth):
    repo,factory,clock=auth
    second=BrowserSessionRepository(factory,seal_key=b'x'*32,scope_hash='a'*64,clock=lambda:clock[0])
    for _ in range(10):repo.new_transaction()
    with pytest.raises(BrowserRateLimited):second.new_transaction()
    clock[0]+=61;second.new_transaction()
def test_scope_change_and_family_expiry_revoke_access(auth):
    repo,factory,clock=auth;r=repo.create_family(identity());grant=repo.mint_access(r)
    other=BrowserSessionRepository(factory,seal_key=b'x'*32,scope_hash='b'*64,clock=lambda:clock[0])
    with pytest.raises(BrowserDenied):other.access_identity(grant.access_token)
    clock[0]+=900
    with pytest.raises(BrowserDenied):repo.refresh_identity(r)
