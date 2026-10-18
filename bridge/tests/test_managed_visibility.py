"""Scoped visibility and native permission/share proofs; no live framework claim."""
import copy
import functools
import hashlib
import importlib
import json
from pathlib import Path
import sys
import types

import pytest

from test_student_isolation import isolated, A, B, APP

FIXTURES = Path(__file__).with_name("fixtures")


@pytest.fixture
def visible(isolated, monkeypatch):
    site=isolated
    module=importlib.import_module("raven_chat_bridge.managed_visibility")
    site.bots["ordinary-bot"]=types.SimpleNamespace(name="ordinary-bot",raven_user="ordinary-bot-user",student_user=None)
    users=[
        dict(name="user-a",user=A,bot=None,type="User",enabled=1,full_name="Same Student Name"),
        dict(name="user-b",user=B,bot=None,type="User",enabled=1,full_name="Same Student Name"),
        dict(name="doctor-user",user="doctor@example.invalid",bot=None,type="User",enabled=1,full_name="Doctor"),
        dict(name="bot-user-a",user=None,bot="bot-a",type="Bot",enabled=1,full_name="Same Student Name Assistant"),
        dict(name="bot-user-b",user=None,bot="bot-b",type="Bot",enabled=1,full_name="Same Student Name Assistant"),
        dict(name="ordinary-bot-user",user=None,bot="ordinary-bot",type="Bot",enabled=1,full_name="Ordinary Bot"),
    ]
    channels={key:site.frappe.get_doc("Raven Channel",key) for key in ("parent-a","parent-b","thread-a","thread-b","peer","doctor")}
    original=site.frappe.get_all
    managers=set()
    def matches(row, filters):
        return all(row.get(key) in value[1] if isinstance(value,list) and value[0]=="in" else row.get(key)==value for key,value in filters.items())
    def get_all(doctype, **kw):
        if doctype=="Has Role" and kw.get("fields"):
            return [{"parent":kw["filters"]["parent"],"role":"System Manager"}] if kw["filters"]["parent"] in managers else []
        if doctype=="Raven Bot": rows=[vars(bot) for bot in site.bots.values()]
        elif doctype=="Raven User": rows=users
        elif doctype=="Raven Channel": rows=[vars(row) for row in channels.values()]
        elif doctype=="Raven Message" and "name" in kw["filters"]: rows=list(site.messages.values())
        else:return original(doctype,**kw)
        rows=[row for row in rows if matches(row,kw.get("filters",{}))]
        return [{field:row.get(field) for field in kw["fields"]} for row in rows]
    monkeypatch.setattr(site.frappe,"get_all",get_all)
    site.frappe.read_only=lambda **kw:lambda fn:fn
    site.frappe.get_cached_value=lambda *args:"Native Name"
    site.frappe.db.escape=lambda value:"'"+value.replace("'","''")+"'"
    native=types.ModuleType("native_visibility_fixture")
    manifest=json.loads((FIXTURES/"pinned_visibility.manifest.json").read_text())
    source=(FIXTURES/"pinned_visibility.py.fixture").read_text()
    assert hashlib.sha256(source.encode()).hexdigest()==manifest["fixture_sha256"]
    native.__dict__.update(frappe=site.frappe,_=lambda text:text,get_users=lambda:users,get_channel_list=lambda hide_archived=False:[dict(vars(row),last_message_details={"text":"native-preview"}) for row in channels.values() if not getattr(row,"is_thread",False)],get_peer_user_id_from_dm_users=lambda row:row.get("dm_user_2"),get_raven_user=lambda raw:next((row['name'] for row in users if row.get('user')==raw or row.get('bot')==raw),None))
    exec(compile(source,str(FIXTURES/"pinned_visibility.py.fixture"),"exec"),native.__dict__)
    user_module=sys.modules["raven.api.raven_users"]
    monkeypatch.setattr(user_module,"get_list",native.get_list,raising=False)
    channel_module=types.ModuleType("raven.api.raven_channel")
    channel_module.get_all_channels=native.get_all_channels
    channel_module.get_channels=native.get_channels
    dm_calls=[]
    channel_module.create_direct_message_channel=lambda **kw:dm_calls.append(kw) or "native-dm"
    monkeypatch.setitem(sys.modules,"raven.api.raven_channel",channel_module)
    return types.SimpleNamespace(site=site,module=module,users=users,channels=channels,managers=managers,dm_calls=dm_calls,native=native)


def test_two_students_with_same_display_name_see_only_their_managed_bot_without_mutating_cache(visible):
    original=copy.deepcopy(visible.users)
    first=visible.module.get_user_list()
    assert {row['name'] for row in first}=={'user-a','user-b','doctor-user','ordinary-bot-user','bot-user-a'}
    visible.site.frappe.session.user=B
    second=visible.module.get_user_list()
    assert {row['name'] for row in second}=={'user-a','user-b','doctor-user','ordinary-bot-user','bot-user-b'}
    assert visible.users==original and first is not visible.users
    assert next(row for row in first if row['name']=='bot-user-a')['full_name']==next(row for row in second if row['name']=='bot-user-b')['full_name']


def test_native_channel_list_shapes_filter_existing_foreign_assistant_dms_only(visible):
    response=visible.module.get_all_channels()
    assert set(response)=={'channels','dm_channels'}
    assert {row['name'] for row in response['dm_channels']}=={'parent-a','peer','doctor'}
    assert {row['name'] for row in visible.module.get_channels()}=={'parent-a','peer','doctor'}
    assert 'parent-b' in visible.channels  # never delete legacy channels


@pytest.mark.parametrize('alias',['bot-b','bot-user-b'])
def test_foreign_managed_dm_aliases_denied_before_native_lookup_or_creation(visible,alias):
    with pytest.raises(PermissionError):visible.module.create_direct_message_channel(alias)
    assert visible.dm_calls==[] and visible.site.writes==[]


@pytest.mark.parametrize('alias',['bot-a','bot-user-a',B,'doctor@example.invalid','ordinary-bot'])
def test_own_and_unmanaged_dm_targets_delegate_raw_input_without_rewriting(visible,alias):
    assert visible.module.create_direct_message_channel(alias)=='native-dm'
    assert visible.dm_calls==[{'user_id':alias}]


def test_ambiguous_raw_bot_name_and_human_user_alias_fails_closed(visible):
    visible.users.append(dict(name='collision',user='bot-a',bot=None,type='User',enabled=1,full_name='Collision'))
    with pytest.raises(PermissionError):visible.module.create_direct_message_channel('bot-a')
    assert visible.dm_calls==[]


@pytest.mark.parametrize('doctype,name', [('Raven User','bot-user-b'),('Raven Bot','bot-b'),('Raven Channel','parent-b'),('Raven Channel','thread-b')])
def test_generic_foreign_managed_document_raises_instead_of_false_share_fallback(visible,doctype,name):
    data=dict(vars(visible.channels[name])) if doctype=='Raven Channel' else {'name':name}
    with pytest.raises(PermissionError):visible.module.managed_document_permission({'doctype':doctype,**data},ptype='read')


@pytest.mark.parametrize('name',['peer','doctor','parent-a'])
def test_unmanaged_and_own_document_hook_continues_native_permission_checks(visible,name):
    assert visible.module.managed_document_permission({'doctype':'Raven Channel',**vars(visible.channels[name])},ptype='read') is True


def test_generic_rest_create_cannot_forge_foreign_managed_dm_or_thread(visible):
    for data in [dict(doctype='Raven Channel',is_direct_message=1,channel_name=A+' _ bot-b'),dict(doctype='Raven Channel',is_direct_message=1,dm_user_1='user-a',dm_user_2='bot-user-b'),dict(doctype='Raven Channel',is_thread=1,is_ai_thread=1,is_dm_thread=1,thread_bot='bot-b',channel_name='root-b')]:
        with pytest.raises(PermissionError):visible.module.validate_private_assistant_channel(data)
    assert visible.site.writes==[] and visible.site.reads==[]


def test_owned_dm_and_thread_validation_preserves_native_nonmanaged_behavior(visible):
    for data in [dict(is_direct_message=1,channel_name=A+' _ bot-a'),dict(is_direct_message=1,dm_user_1='user-a',dm_user_2='bot-user-a'),dict(is_direct_message=1,channel_name=A+' _ '+B),dict(is_thread=1,is_ai_thread=1,is_dm_thread=1,thread_bot='bot-a',channel_name='root-a')]:
        visible.module.validate_private_assistant_channel(data)
    assert visible.site.writes==[]


def test_system_manager_exception_is_explicit_and_native_behavior_still_delegated(visible):
    visible.managers.add(A)
    assert visible.module.get_user_list() is visible.users
    assert visible.module.create_direct_message_channel('bot-b')=='native-dm'
    assert visible.module.managed_document_permission({'doctype':'Raven User','name':'bot-user-b'}) is True
    assert visible.module.user_query_conditions()==''


def test_query_conditions_escape_effective_user_and_reference_only_managed_exclusion(visible):
    user="student' OR 1=1 --"
    for function in (visible.module.user_query_conditions,visible.module.bot_query_conditions,visible.module.channel_query_conditions):
        condition=function(user)
        assert "student'' OR 1=1 --" in condition and 'BINARY' in condition and 'student_user' in condition
        assert 'DELETE' not in condition and 'UPDATE' not in condition


def _native_permissions(visible, monkeypatch, methods, role_read=True, shared=True):
    frappe=visible.site.frappe
    frappe.flags={}
    frappe.is_table=lambda doctype:False
    frappe.get_meta=lambda doctype:types.SimpleNamespace(name=doctype,issingle=False,is_submittable=False,allow_import=False)
    frappe.get_hooks=lambda hook:{'Raven User':methods}
    frappe.call=lambda method,**kw:method(**kw)
    frappe.bold=str
    shares=[]
    frappe.share=types.SimpleNamespace(get_shared=lambda *a,**kw:shares.append((a,kw)) or (['shared-name'] if shared else []))
    native={'frappe':frappe,'functools':functools,'copy':copy,'_':lambda value:value,'cint':int,'msgprint':lambda *a,**kw:None,'push_perm_check_log':lambda *a,**kw:None,'get_role_permissions':lambda *a,**kw:{'read':int(role_read)},'has_user_permission':lambda *a,**kw:True,'get_doc_name':lambda doc:doc['name'],'get_doctype_ptype_map':lambda:{}}
    fixture=FIXTURES/'pinned_permissions.py.fixture'
    manifest=json.loads(fixture.with_name('pinned_permissions.manifest.json').read_text())
    assert hashlib.sha256(fixture.read_bytes()).hexdigest()==manifest['fixture_sha256']
    exec(compile(fixture.read_text(),str(fixture),'exec'),native)
    class Doc(dict):
        __getattr__=dict.__getitem__
    doc=Doc(doctype='Raven User',name='bot-user-b',owner=B)
    return native,doc,shares


def test_actual_pinned_permissions_guard_first_raises_before_share_fallback(visible,monkeypatch):
    native,doc,shares=_native_permissions(visible,monkeypatch,[lambda **kw:False,visible.module.managed_document_permission])
    with pytest.raises(PermissionError):native['has_permission']('Raven User',doc=doc,user=A,print_logs=False)
    assert shares==[]


def test_wrong_native_hook_order_proves_required_operational_stop_not_privacy_success(visible,monkeypatch):
    native,doc,shares=_native_permissions(visible,monkeypatch,[visible.module.managed_document_permission,lambda **kw:False])
    assert native['has_permission']('Raven User',doc=doc,user=A,print_logs=False) is True
    assert len(shares)==1  # unsafe effective order MUST be a G2 STOP


def test_guard_true_for_own_doc_does_not_grant_missing_native_role(visible,monkeypatch):
    native,doc,shares=_native_permissions(visible,monkeypatch,[lambda **kw:True,visible.module.managed_document_permission],role_read=False,shared=False)
    doc['name']='bot-user-a';doc['owner']=A
    assert native['has_permission']('Raven User',doc=doc,user=A,print_logs=False) is False


def test_actual_pinned_native_existing_dm_branch_bound_result_and_foreign_precheck(visible,monkeypatch):
    module=visible.module
    native_module=sys.modules['raven.api.raven_channel']
    monkeypatch.setattr(native_module,'create_direct_message_channel',visible.native.create_direct_message_channel)
    calls=[]
    original=visible.site.frappe.db.get_value
    returned=['parent-a']
    def get_value(doctype,filters=None,field=None,fieldname=None,**kw):
        if doctype=='Raven Channel':
            calls.append(filters)
            return returned[0]
        return original(doctype,filters,field or fieldname,**kw)
    monkeypatch.setattr(visible.site.frappe.db,'get_value',get_value)
    monkeypatch.setattr(module.pilot_scope,'enabled',lambda:True)
    monkeypatch.setattr(module.pilot_scope,'scope',lambda:{'phase':'bound'})
    monkeypatch.setattr(module.pilot_scope,'require_identity',lambda *a,**kw:None)
    checked=[]
    def require_channel(user,channel):
        checked.append((user,channel))
        if channel!='parent-a':raise PermissionError('binding mismatch')
    monkeypatch.setattr(module.pilot_scope,'require_channel',require_channel)
    with pytest.raises(PermissionError):module.create_direct_message_channel('bot-b')
    assert calls==[]
    assert module.create_direct_message_channel('bot-a')=='parent-a'
    assert checked==[(A,'parent-a')]
    returned[0]='unexpected-own-parent'
    with pytest.raises(PermissionError):module.create_direct_message_channel('bot-a')
    assert checked[-1]==(A,'unexpected-own-parent')
    returned[0]='peer'
    assert module.create_direct_message_channel(B)=='peer'
    assert checked[-1]==(A,'unexpected-own-parent')
    assert visible.site.writes==[]


def test_permission_hot_path_queries_exact_bot_metadata_not_global_scan(visible,monkeypatch):
    original=visible.site.frappe.get_all
    queries=[]
    def get_all(doctype,**kw):
        if doctype=='Raven Bot':queries.append(kw)
        return original(doctype,**kw)
    monkeypatch.setattr(visible.site.frappe,'get_all',get_all)
    assert visible.module.managed_document_permission({'doctype':'Raven User','name':'bot-user-a'}) is True
    assert len(queries)==2
    assert all(q['filters'] and q['fields']==['name','raven_user','student_user'] for q in queries)
    assert all(list(q['filters'].values())[0]==['in',['bot-user-a']] for q in queries)
