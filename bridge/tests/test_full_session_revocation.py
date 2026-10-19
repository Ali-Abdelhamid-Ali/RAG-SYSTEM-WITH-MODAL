import json
from types import SimpleNamespace as NS
import pytest
from full_auth_double import auth_site, site  # noqa: F401


def test_logout_revokes_pending_and_acked_grants_not_durable_ownership(auth_site):
    s=auth_site; result=s.full_browser.bootstrap(**s.args).get_json()['message']
    original=json.dumps(s.owner,sort_keys=True)
    grant=next(iter(s.rows[s.full_sessions.GRANT].values()));grant['state']='acked'
    value=s.full_browser.logout(result['family_id']).get_json()['message']
    assert value['preserve_durable_data'] is True
    assert next(iter(s.rows[s.full_sessions.SESSION].values()))['state']=='revoked'
    assert next(iter(s.rows[s.full_sessions.GRANT].values()))['state']=='revoked'
    assert original==json.dumps(s.owner,sort_keys=True)
    assert any(json.loads(row['event_json'])['payload']['domain']=='session.revoke' for row in s.rows[s.full_sessions.EVENT].values())
    with pytest.raises(PermissionError):s.full_browser.renew(**(s.args|{'transaction_id':'40000000-0000-4000-8000-000000000004'}),family_id=result['family_id'])


def test_user_save_fences_real_doc_target_without_credential_access(auth_site):
    s=auth_site;s.full_browser.bootstrap(**s.args)
    s.full_sessions.revoke_user(NS(name=s.f.session.user,enabled=1),'on_update')
    assert next(iter(s.rows[s.full_sessions.SESSION].values()))['state']=='revoked'
    assert not any('password' in str(item) or '__Auth' in str(item) for item in s.trace)


def test_native_logout_fences_current_sid_and_is_idempotent(auth_site):
    s=auth_site;s.full_browser.bootstrap(**s.args)
    s.full_sessions.on_logout(login_manager=NS(user=s.f.session.user))
    count=len(s.rows[s.full_sessions.EVENT])
    s.full_sessions.on_logout(login_manager=NS(user=s.f.session.user))
    assert len(s.rows[s.full_sessions.EVENT])==count


def test_relogin_creates_new_family_without_rewriting_old_owner(auth_site):
    s=auth_site; first=s.full_browser.bootstrap(**s.args).get_json()['message']
    s.full_sessions.on_logout(login_manager=NS())
    sid='synthetic-second-native-session-00000002'
    s.f.session.sid=sid;s.f.local.session_obj.sid=sid;s.f.local.request.cookies['sid']=sid
    s.put('Sessions',sid,sid=sid,user=s.f.session.user,status='Active',lastupdate='2026-10-19 00:00:00')
    s.full_sessions.on_session_creation(login_manager=NS())
    second=s.full_browser.bootstrap(**(s.args|{'transaction_id':'50000000-0000-4000-8000-000000000005'})).get_json()['message']
    assert first['family_id']!=second['family_id']
    rows=list(s.rows[s.full_sessions.SESSION].values())
    assert rows[0]['owner_digest']==rows[1]['owner_digest']
    assert rows[1]['session_epoch']>rows[0]['session_epoch']


def test_expired_or_missing_native_context_never_renews_from_saved_row(auth_site,monkeypatch):
    s=auth_site;result=s.full_browser.bootstrap(**s.args).get_json()['message']
    s.f.local.request=None
    with pytest.raises(PermissionError):s.full_browser.renew(**s.args,family_id=result['family_id'])
    assert len(s.rows[s.full_sessions.GRANT])==1


def test_assistant_only_logout_can_rebootstrap_with_same_live_frappe_login(auth_site):
    s=auth_site;before=dict(s.owner)
    first=s.full_browser.bootstrap(**s.args).get_json()['message']
    s.full_browser.logout(first['family_id'])
    second=s.full_browser.bootstrap(**(s.args|{'transaction_id':'60000000-0000-4000-8000-000000000006'})).get_json()['message']
    assert first['family_id']!=second['family_id']
    assert s.owner==before
    rows=list(s.rows[s.full_sessions.SESSION].values())
    assert rows[0]['state']=='revoked' and rows[1]['state']=='active'
    assert rows[0]['sid_digest']==rows[1]['sid_digest'] and rows[1]['session_epoch']>rows[0]['session_epoch']
    args=s.args|{'transaction_id':'70000000-0000-4000-8000-000000000007'}
    with pytest.raises(PermissionError):s.full_browser.renew(**args,family_id=first['family_id'])
    s.f.session.user='Guest'
    with pytest.raises(PermissionError):s.full_browser.bootstrap(**args)


def test_deleted_native_session_while_waiting_for_user_lock_is_denied(auth_site,monkeypatch):
    s=auth_site;get_doc=s.f.get_doc
    def after_wait(doctype,*args,**kwargs):
        if doctype=='User' and kwargs.get('for_update'):
            s.rows['Sessions'].clear()
        return get_doc(doctype,*args,**kwargs)
    monkeypatch.setattr(s.f,'get_doc',after_wait)
    with pytest.raises(PermissionError):s.full_browser.bootstrap(**s.args)
    assert not s.rows.get(s.full_sessions.GRANT)


@pytest.mark.parametrize('case',['memory-expiry','absolute-end','primary-expiry','inactive'])
def test_native_expiry_is_rechecked_after_lock_not_from_saved_authority(auth_site,case):
    s=auth_site
    if case=='memory-expiry':s.f.native_elapsed=3601
    if case=='absolute-end':s.f.session.data.session_end='2000-01-01T00:00:00+00:00'
    if case=='primary-expiry':next(iter(s.rows['Sessions'].values()))['lastupdate']='2000-01-01 00:00:00'
    if case=='inactive':next(iter(s.rows['Sessions'].values()))['status']='Inactive'
    with pytest.raises(PermissionError):s.full_browser.bootstrap(**s.args)
    assert not s.rows.get(s.full_sessions.GRANT)


def seed_families(s, count, *, delete_old_native=False):
    import uuid
    receipts=[]
    for index in range(count):
        sid='synthetic-cap-native-session-'+str(index).zfill(8)
        if delete_old_native:s.rows['Sessions'].clear()
        s.f.session.sid=sid;s.f.local.session_obj.sid=sid;s.f.local.request.cookies['sid']=sid
        s.put('Sessions',sid,sid=sid,user=s.f.session.user,status='Active',lastupdate='2026-10-19 00:00:00')
        receipts.append(s.full_browser.bootstrap(**(s.args|{'transaction_id':str(uuid.uuid4())})).get_json()['message'])
    return receipts


@pytest.mark.parametrize('count',[15,16])
def test_active_family_budget_allows_fifteen_and_sixteen(auth_site,count):
    s=auth_site
    seed_families(s,count)
    assert len(s.rows[s.full_sessions.SESSION])==count
    assert len(s.rows[s.full_sessions.GRANT])==count


def test_sixteen_families_reuse_current_sid_without_new_family(auth_site):
    import uuid
    s=auth_site;receipts=seed_families(s,16)
    reply=s.full_browser.bootstrap(**(s.args|{'transaction_id':str(uuid.uuid4())})).get_json()['message']
    assert reply['family_id']==receipts[-1]['family_id']
    assert len(s.rows[s.full_sessions.SESSION])==16


def test_deleted_native_sids_still_count_and_seventeenth_is_atomic_denial(auth_site,monkeypatch):
    import copy,uuid
    s=auth_site;seed_families(s,16,delete_old_native=True)
    assert len(s.rows['Sessions'])==1
    sid='synthetic-cap-native-session-00000017'
    s.rows['Sessions'].clear()
    s.put('Sessions',sid,sid=sid,user=s.f.session.user,status='Active',lastupdate='2026-10-19 00:00:00')
    s.f.session.sid=sid;s.f.local.session_obj.sid=sid;s.f.local.request.cookies['sid']=sid
    owned=[s.full_sessions.SESSION,s.full_sessions.GRANT,s.full_sessions.EVENT]
    before={name:copy.deepcopy(s.rows[name]) for name in owned}
    original=s.f.db.get_values;seen=[]
    def observed(doctype,*args,**kwargs):
        if doctype==s.full_sessions.SESSION and kwargs['filters'].get('state')=='active' and 'sid_digest' not in kwargs['filters']:
            assert kwargs['limit']==17 and kwargs['for_update'] is True and kwargs['cache'] is False
            seen.append(True)
        return original(doctype,*args,**kwargs)
    monkeypatch.setattr(s.f.db,'get_values',observed)
    for _ in range(2):
        with pytest.raises(PermissionError):s.full_browser.bootstrap(**(s.args|{'transaction_id':str(uuid.uuid4())}))
    assert len(seen)==2
    assert {name:s.rows[name] for name in owned}==before


@pytest.mark.parametrize('enabled',[0,1])
def test_user_security_save_revokes_all_sixteen_without_partial_skip(auth_site,enabled):
    s=auth_site;seed_families(s,16,delete_old_native=True)
    owner=dict(s.owner)
    s.full_sessions.revoke_user(NS(name=s.f.session.user,enabled=enabled),'on_update')
    assert len(s.rows[s.full_sessions.SESSION])==16
    assert all(row['state']=='revoked' for row in s.rows[s.full_sessions.SESSION].values())
    assert all(row['state']=='revoked' for row in s.rows[s.full_sessions.GRANT].values())
    events=[json.loads(row['event_json'])['payload'] for row in s.rows[s.full_sessions.EVENT].values()]
    assert len([event for event in events if event['domain']=='session.revoke'])==16
    assert s.owner==owner
