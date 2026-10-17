"""Native facade control/ACL tests with synthetic ORM and verifier ports.
No live Frappe or real OAuth/signature transport claim; the shared verifier itself
remains unchanged and must also pass the signed HTTP integration gate.
"""
import importlib
import types
import pytest
from test_student_isolation import isolated, A, B

@pytest.fixture
def context_site(isolated,monkeypatch):
    f=isolated.frappe
    f.conf['raven_service_auth_mode']='signed'
    f.request=types.SimpleNamespace(method='POST',headers={})
    module=importlib.import_module('raven_chat_bridge.browser_auth')
    events=importlib.import_module('raven_chat_bridge.events')
    lms=importlib.import_module('raven_chat_bridge.lms_read')
    signatures=[];reads=[]
    def verify(**kwargs):signatures.append(kwargs)
    monkeypatch.setattr(events,'verify_frappe_request',verify)
    # Actual existing binding/Student/bot/parent/thread helpers use ORM ports.
    base_get_all=f.get_all
    def get_all(kind,**kwargs):
        reads.append(kind)
        assert signatures, 'data read before authentication'
        if kind=='Has Role':return ['LMS Student'] if kwargs.get('pluck') else [{'parent':A,'role':'LMS Student'}]
        if kind=='Raven Channel':
            docs=[f.get_doc('Raven Channel',n) for n in ['parent-a','parent-b','thread-a','thread-b','peer','doctor']]
            return [{field:getattr(d,field,None) for field in kwargs['fields']} for d in docs
                if all(getattr(d,k,None)==v for k,v in kwargs['filters'].items())]
        return base_get_all(kind,**kwargs)
    f.get_all=f.db.get_all=get_all
    monkeypatch.setattr(lms,'enrolled_live_lms_courses',lambda owner,limit:([],0))
    return types.SimpleNamespace(f=f,module=module,events=events,signatures=signatures,reads=reads,original=isolated)

def test_existing_private_scope_ignores_guest_session_and_allows_empty_enrollment(context_site):
    site=context_site
    site.f.session.user='Guest'
    result=site.module._native_browser_context(A)
    assert result==dict(schema_version=1,owner_user_id=A,parent_channel='parent-a',thread_channels=['thread-a'])
    assert site.signatures[0]['owner_user_id']==A and site.signatures[0]['channel_id'] is None
    assert not site.original.writes

@pytest.mark.parametrize('mode',['development',None,''])
def test_context_is_signed_only_before_reads(context_site,mode):
    site=context_site;site.f.conf['raven_service_auth_mode']=mode
    with pytest.raises(PermissionError):site.module._native_browser_context(A)
    assert not site.reads and not site.original.writes

def test_signature_refusal_precedes_all_data_and_no_session_fallback(context_site,monkeypatch):
    site=context_site
    from raven_chat_bridge.service_auth import BridgeServiceAuthError
    monkeypatch.setattr(site.events,'verify_frappe_request',lambda **kw:(_ for _ in ()).throw(BridgeServiceAuthError()))
    with pytest.raises(PermissionError):site.module._native_browser_context(A)
    assert not site.reads and not site.original.writes

def test_body_owner_cannot_change_verified_owner(context_site,monkeypatch):
    site=context_site
    from raven_chat_bridge.service_auth import BridgeServiceAuthError
    def verify(**kwargs):
        if kwargs['owner_user_id']!=A:raise BridgeServiceAuthError()
    monkeypatch.setattr(site.events,'verify_frappe_request',verify)
    with pytest.raises(PermissionError):site.module._native_browser_context(B)
    assert not site.reads

def test_disabled_student_is_denied_after_verification(context_site,monkeypatch):
    site=context_site;base=site.f.db.get_value
    monkeypatch.setattr(site.f.db,'get_value',lambda kind,*args,**kw:0 if kind=='User' else base(kind,*args,**kw))
    with pytest.raises(PermissionError):site.module._native_browser_context(A)
    assert site.signatures and not site.original.writes

def test_context_thread_overflow_denies_not_truncates(context_site,monkeypatch):
    site=context_site;base=site.f.get_all
    def rows(kind,**kwargs):
        if kind=='Raven Channel' and kwargs['filters'].get('is_thread')==1:
            assert kwargs['limit']==65
            return [{'name':'thread-'+str(i)} for i in range(65)]
        return base(kind,**kwargs)
    monkeypatch.setattr(site.f,'get_all',rows)
    with pytest.raises(PermissionError):site.module._native_browser_context(A)
    assert not site.original.writes

def test_peer_thread_is_never_admitted(context_site,monkeypatch):
    site=context_site;base=site.f.get_all
    monkeypatch.setattr(site.f,'get_all',lambda kind,**kw:[{'name':'thread-b'}]
        if kind=='Raven Channel' and kw['filters'].get('is_thread')==1 else base(kind,**kw))
    with pytest.raises(PermissionError):site.module._native_browser_context(A)
    assert not site.original.writes

def test_public_facade_is_post_only_and_wsgi_exact_method():
    from pathlib import Path
    import ast
    root=Path(__file__).resolve().parents[1]
    tree=ast.parse((root/'raven_chat_bridge/api.py').read_text())
    [func]=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='native_browser_context']
    assert func.name=='native_browser_context'
    assert {kw.arg:ast.literal_eval(kw.value) for kw in func.decorator_list[0].keywords}=={'allow_guest':True,'methods':['POST']}
    wsgi=ast.parse((root/'raven_chat_bridge/wsgi_s2s_guard.py').read_text())
    assignment=next(n for n in wsgi.body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='S2S_METHODS' for t in n.targets))
    assert 'raven_chat_bridge.api.native_browser_context' in ast.literal_eval(assignment.value.args[0])


def test_pilot_revoked_enrollment_and_bootstrap_fail_closed(context_site,monkeypatch):
    site=context_site
    site.f.conf.update(raven_chat_bridge_pilot_enabled=True,raven_chat_bridge_pilot_site='synthetic.invalid',
        raven_chat_bridge_pilot_user=A,raven_chat_bridge_pilot_phase='bound',raven_chat_bridge_pilot_course='course-1',
        raven_chat_bridge_pilot_parent_channel='parent-a',raven_chat_bridge_pilot_thread_channels=[])
    state={'enrolled':True};base=site.f.get_all
    def rows(kind,**kw):
        if kind=='User':return [{'name':A,'enabled':1}]
        if kind=='LMS Enrollment':return [{'member':A,'course':'course-1'}] if state['enrolled'] else []
        if kind=='LMS Course':return [{'name':'course-1','published':1,'upcoming':0}]
        return base(kind,**kw)
    monkeypatch.setattr(site.f,'get_all',rows)
    assert site.module._native_browser_context(A)['thread_channels']==[]
    state['enrolled']=False
    with pytest.raises(PermissionError):site.module._native_browser_context(A)
    state['enrolled']=True;site.f.conf['raven_chat_bridge_pilot_phase']='bootstrap'
    with pytest.raises(PermissionError):site.module._native_browser_context(A)
    assert not site.original.writes


@pytest.mark.parametrize("revoked", ["membership", "permission"])
def test_revoked_thread_access_denies_context_while_parent_remains_accessible(context_site, monkeypatch, revoked):
    site = context_site
    assert site.module._native_browser_context(A)["thread_channels"] == ["thread-a"]
    base_exists = site.f.db.exists
    if revoked == "membership":
        monkeypatch.setattr(site.f.db, "exists", lambda kind, filters:
            False if kind == "Raven Channel Member" and filters["channel_id"] == "thread-a"
            else base_exists(kind, filters))
    else:
        monkeypatch.setattr(site.f, "has_permission", lambda kind, action, name, **kw: name != "thread-a")
    assert site.module._has_current_channel_access(A, "raven-a", "parent-a")
    # Existing ownership helper still proves the parent; it does not prove thread access.
    assert site.module._authorized_thread_bot(A, "thread-a") is not None
    with pytest.raises(PermissionError):
        site.module._native_browser_context(A)
    assert site.signatures and not site.original.writes
