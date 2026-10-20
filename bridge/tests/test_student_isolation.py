"""Two owners with nonpilot policy; execute pinned native send functions locally.

This is a source-execution proof with a fake ORM, not live Raven ACL validation.
"""
import importlib
import hashlib
import json
from pathlib import Path
import re
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT
A, B = "student-a@example.invalid", "student-b@example.invalid"


@pytest.fixture
def isolated(monkeypatch):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.syspath_prepend(str(APP))
    frappe = types.ModuleType("frappe")
    frappe.conf = {"raven_chat_bridge_enabled": True, "raven_chat_bridge_student_roles": ["LMS Student"]}
    frappe.session = types.SimpleNamespace(user=A)
    frappe.local = types.SimpleNamespace(site="synthetic.invalid")
    frappe.PermissionError, frappe.ValidationError = PermissionError, ValueError
    frappe.whitelist = lambda **kw: lambda fn: fn
    frappe.parse_json = json.loads
    frappe.throw = lambda value: (_ for _ in ()).throw(ValueError(value))
    frappe.utils = types.SimpleNamespace(strip_html_tags=lambda text: re.sub('<[^>]*>', '', text))
    frappe.has_permission = lambda *a, **kw: True
    bots, channels, messages, content_reads, writes = {}, {}, {}, [], []
    after_commit, cache_invalidations = [], []
    frappe.clear_document_cache = lambda *args: cache_invalidations.append(args)
    for owner, key in ((A, "a"), (B, "b")):
        bots["bot-"+key] = types.SimpleNamespace(name="bot-"+key, student_user=owner, raven_user="bot-user-"+key, model_provider="Local LLM", is_ai_bot=True)
        channels["parent-"+key] = types.SimpleNamespace(name="parent-"+key, is_direct_message=True, is_thread=False, dm_user_1="user-"+key, dm_user_2="bot-user-"+key)
        channels["thread-"+key] = types.SimpleNamespace(name="thread-"+key, is_thread=True, is_ai_thread=True, is_dm_thread=True, thread_bot="bot-"+key, channel_name="root-"+key)
        messages["root-"+key] = dict(name="root-"+key, owner=owner, channel_id="parent-"+key, message_batch_id="root-batch-"+key, text="private root", message_type="Text")
    channels["peer"] = types.SimpleNamespace(name="peer", is_direct_message=True, is_thread=False, dm_user_1="user-a", dm_user_2="user-b")
    channels["doctor"] = types.SimpleNamespace(name="doctor", is_direct_message=True, is_thread=False, dm_user_1="user-a", dm_user_2="doctor-user")
    def get_value(doctype, filters, field, **kw):
        if doctype == "User": return 1 if field == "enabled" else "Same Student Name"
        if doctype == "Raven User":
            if isinstance(filters, dict): return "user-a" if filters["user"] == A else "user-b"
            key = filters.rsplit('-',1)[-1]
            return {"type":"Bot","bot":"bot-"+key,"enabled":1} if kw.get("as_dict") else "Old Label"
        if doctype == "Raven Bot":
            if "student_user" in filters: return "bot-a" if filters["student_user"] == A else "bot-b"
            return next((bot.name for bot in bots.values() if bot.raven_user == filters.get("raven_user")), None)
        if doctype == "Raven Message": return messages.get(filters, {}).get(field)
        raise AssertionError((doctype, filters, field))
    def exists(doctype, filters):
        if doctype == "Student": return True
        if doctype == "Raven Channel Member":
            key = filters["user_id"].rsplit('-',1)[-1]
            return filters["channel_id"] in {"parent-"+key,"thread-"+key,"peer","doctor"}
        return False
    def get_all(doctype, **kw):
        if doctype == "Has Role": return ["LMS Student"]
        if doctype == "Raven Message":
            filters = kw["filters"]
            selected = [row for row in messages.values() if row.get("message_batch_id") == filters.get("message_batch_id")]
            if kw.get("pluck"): return [row[kw["pluck"]] for row in selected]
            assert not {"text", "file", "content"}.intersection(kw["fields"])
            return [{field: row.get(field) for field in kw["fields"]} for row in selected]
        if doctype == "Raven Channel":
            return [{field:getattr(channel,field,None) for field in kw["fields"]} for channel in channels.values() if all(getattr(channel,key,None)==value for key,value in kw["filters"].items())]
        raise AssertionError(doctype)
    class Document(types.SimpleNamespace):
        def insert(self):
            self.name = "new-"+str(len(messages));self.owner=frappe.session.user
            messages[self.name]=vars(self).copy();writes.append(self.name)
            return self
    def get_doc(doctype, name=None):
        if isinstance(doctype, dict): return Document(**doctype, flags=types.SimpleNamespace())
        if doctype == "Raven Bot": return bots[name]
        if doctype == "Raven Channel": return channels[name]
        if doctype == "Raven Message": content_reads.append(name);return types.SimpleNamespace(**messages[name])
        raise AssertionError((doctype,name))
    frappe.db = types.SimpleNamespace(get_value=get_value, exists=exists, get_all=get_all, set_value=lambda *a, **kw:writes.append((a,kw)), after_commit=types.SimpleNamespace(add=after_commit.append))
    frappe.get_all, frappe.get_doc = get_all, get_doc
    monkeypatch.setitem(sys.modules,"frappe",frappe)
    fixture=Path(__file__).with_name("fixtures")/"pinned_send_batch.py.fixture"
    manifest=json.loads(fixture.with_name("pinned_send_batch.manifest.json").read_text())
    assert hashlib.sha256(fixture.read_bytes()).hexdigest()==manifest["fixture_sha256"]
    native=types.ModuleType("raven.api.raven_message")
    native.__dict__.update(frappe=frappe,_=lambda text:text)
    exec(compile(fixture.read_text(),str(fixture),"exec"),native.__dict__)
    for name in ("raven","raven.api"):
        monkeypatch.setitem(sys.modules,name,types.ModuleType(name))
    monkeypatch.setitem(sys.modules,"raven.api.raven_message",native)
    users=types.ModuleType("raven.api.raven_users")
    users.get_users=types.SimpleNamespace(clear_cache=lambda:cache_invalidations.append("native-users-list"))
    monkeypatch.setitem(sys.modules,"raven.api.raven_users",users)
    guard=importlib.import_module("raven_chat_bridge.raven_message_guard")
    return types.SimpleNamespace(frappe=frappe,guard=guard,native=native,messages=messages,reads=content_reads,writes=writes,bots=bots,after_commit=after_commit,cache_invalidations=cache_invalidations)


def _batch(site, owner=A, channel="thread-a", client="batch-a", name="message-a"):
    site.messages[name]=dict(name=name, owner=owner, channel_id=channel, message_batch_id=client, text="private assistant text", message_type="Text")


def test_pinned_native_function_exposes_existing_batch_before_guard_source_proof(isolated):
    _batch(isolated)
    isolated.frappe.session.user=B
    returned=isolated.native.send_message_with_attachments(channel_id="thread-b",content="retry",client_id="batch-a")
    assert returned[0].text == "private assistant text" and isolated.reads == ["message-a"]
    isolated.reads.clear()
    with pytest.raises(PermissionError): isolated.guard.send_message_with_attachments(channel_id="thread-b",content="retry",client_id="batch-a")
    assert isolated.reads == [] and isolated.writes == []


@pytest.mark.parametrize("requested", ["thread-a","thread-b","peer","doctor"])
def test_foreign_existing_batch_denied_before_native_content_even_with_own_requested_channel(isolated, requested):
    _batch(isolated)
    isolated.frappe.session.user=B
    with pytest.raises(PermissionError): isolated.guard.send_message_with_attachments(channel_id=requested,content="retry",client_id="batch-a")
    assert isolated.reads == [] and isolated.writes == []


def test_new_send_and_same_owner_retry_use_actual_pinned_implementation(isolated):
    first=isolated.guard.send_message_with_attachments(channel_id="thread-a",content="hello",client_id="fresh")
    assert len(first)==1 and first[0].owner==A
    second=isolated.guard.send_message_with_attachments(channel_id="thread-a",content="retry",client_id="fresh")
    assert first[0].name==second[0].name and len(isolated.writes)==1


def test_mixed_batch_and_dispatch_disabled_never_disable_privacy(isolated):
    _batch(isolated)
    _batch(isolated,owner=B,channel="thread-b",name="message-b")
    isolated.frappe.conf["raven_chat_bridge_enabled"]=False
    with pytest.raises(PermissionError): isolated.guard.send_message_with_attachments(channel_id="thread-a",content="retry",client_id="batch-a")
    assert isolated.reads == [] and isolated.writes == []


def test_unmanaged_native_behavior_delegates_unchanged(isolated):
    _batch(isolated,owner=B,channel="peer")
    returned=isolated.guard.send_message_with_attachments(channel_id="doctor",content="retry",client_id="batch-a")
    assert returned[0].channel_id == "peer" and isolated.reads == ["message-a"]


def test_racing_foreign_batch_is_denied_after_delegate_before_serialization(isolated, monkeypatch):
    original=isolated.native.send_message_with_attachments
    def race(**kwargs):
        _batch(isolated,owner=B,channel="thread-b",client="race")
        return original(**kwargs)
    monkeypatch.setattr(isolated.native,"send_message_with_attachments",race)
    with pytest.raises(PermissionError): isolated.guard.send_message_with_attachments(channel_id="thread-a",content="retry",client_id="race")
    assert isolated.writes == []


@pytest.mark.parametrize("channel", ["thread-b","peer","doctor"])
def test_actual_bridge_history_files_status_and_hooks_isolate_nonpilot_owners(isolated, channel, monkeypatch):
    events=importlib.import_module("raven_chat_bridge.events")
    actions=importlib.import_module("raven_chat_bridge.library_actions")
    outbound=[]
    monkeypatch.setattr(events.requests,"request",lambda *a,**kw:outbound.append(1))
    assert events._authorized_thread_bot(A,channel) is None
    message=types.SimpleNamespace(owner=A,channel_id=channel,is_bot_message=False,message_type="Text",text="a question")
    assert events.initial_dm_bot(message) is None
    events.enqueue_student_message(message)
    with pytest.raises(PermissionError): events.get_chat_history(channel)
    with pytest.raises(PermissionError): actions.library_job_status(channel,"forged-job")
    assert outbound == [] and isolated.reads == [] and isolated.writes == []


def test_display_name_migration_preserves_distinct_stable_ids_for_equal_student_names(isolated):
    module=importlib.import_module("raven_chat_bridge.provisioning")
    original_names=[bot.name for bot in isolated.bots.values()]
    for owner,key in ((A,"a"),(B,"b")):
        isolated.frappe.session.user=owner
        module._sync_student_bot_display(isolated.bots["bot-"+key],owner)
    assert [bot.name for bot in isolated.bots.values()]==original_names
    assert module._student_bot_name(A)!=module._student_bot_name(B)
    updates=[entry[0] for entry in isolated.writes]
    assert [entry[1] for entry in updates]==["bot-user-a","bot-user-b"]
    assert all(entry[2]["full_name"]=="Same Student Name Assistant" for entry in updates)
    isolated.writes.clear();isolated.frappe.session.user=A
    with pytest.raises(PermissionError): module._sync_student_bot_display(isolated.bots["bot-b"],A)
    assert isolated.writes == []


def test_raven_load_resolves_existing_binding_read_only_and_never_creates_bot(isolated, monkeypatch):
    module=importlib.import_module("raven_chat_bridge.browser_auth")
    monkeypatch.setattr(importlib.import_module("raven_chat_bridge.provisioning"),"ensure_assistant",lambda:pytest.fail("Raven load must not provision"))
    assert module._native_browser_binding(A,"/raven/dm-channel/peer")==("parent-a",None)
    assert module._native_browser_binding(A,"/raven/dm-channel/parent-a/thread/thread-a")==("parent-a","thread-a")
    assert module._native_browser_binding(A,"/raven/dm-channel/parent-a/thread/thread-b")==("parent-a",None)
    assert isolated.writes == [] and isolated.reads == []


def test_no_existing_bot_on_raven_load_never_provisions_or_writes(isolated):
    module=importlib.import_module("raven_chat_bridge.browser_auth")
    original=isolated.frappe.db.get_value
    isolated.frappe.db.get_value=lambda doctype, filters, field, **kw: None if doctype=="Raven Bot" else original(doctype,filters,field,**kw)
    with pytest.raises(PermissionError): module._native_browser_binding(A,"/raven/dm-channel/peer")
    assert isolated.reads == [] and isolated.writes == []


@pytest.mark.parametrize("doctype", ["Raven Channel", "Raven Bot"])
def test_classification_read_error_denies_before_native_content(isolated, monkeypatch, doctype):
    _batch(isolated)
    original=isolated.frappe.get_doc
    def failed(kind, name=None):
        if kind==doctype: raise RuntimeError("metadata unavailable")
        return original(kind,name)
    monkeypatch.setattr(isolated.frappe,"get_doc",failed)
    with pytest.raises(PermissionError): isolated.guard.send_message_with_attachments(channel_id="thread-b",content="retry",client_id="batch-a")
    assert isolated.reads == [] and isolated.writes == []


@pytest.mark.parametrize("doctype", ["Raven Channel", "Raven Bot"])
def test_post_delegate_classification_unknown_denies_before_serialization(isolated, monkeypatch, doctype):
    _batch(isolated)
    original=isolated.frappe.get_doc
    def native(**kwargs):
        def failed(kind, name=None):
            if kind==doctype: raise RuntimeError("metadata unavailable after delegation")
            return original(kind,name)
        monkeypatch.setattr(isolated.frappe,"get_doc",failed)
        return [types.SimpleNamespace(**isolated.messages["message-a"])]
    monkeypatch.setattr(isolated.native,"send_message_with_attachments",native)
    with pytest.raises(PermissionError): isolated.guard.send_message_with_attachments(channel_id="thread-a",content="retry",client_id="batch-a")
    assert isolated.reads == [] and isolated.writes == []


def test_malformed_bot_lookup_and_mismatched_bot_document_cannot_become_unmanaged(isolated, monkeypatch):
    _batch(isolated,channel="parent-a")
    original=isolated.frappe.db.get_value
    monkeypatch.setattr(isolated.frappe.db,"get_value",lambda kind, filters, field, **kw: 17 if kind=="Raven Bot" and "raven_user" in filters else original(kind,filters,field,**kw))
    with pytest.raises(PermissionError): isolated.guard.send_message_with_attachments(channel_id="parent-a",content="retry",client_id="batch-a")
    assert isolated.reads == []
    monkeypatch.setattr(isolated.frappe.db,"get_value",original)
    isolated.bots["bot-a"].name="mismatched"
    with pytest.raises(PermissionError): isolated.guard.send_message_with_attachments(channel_id="parent-a",content="retry",client_id="batch-a")
    assert isolated.reads == [] and isolated.writes == []


def test_native_override_signature_and_hook_target_match_pinned_composer(isolated):
    import ast
    import runpy
    source=ast.parse((APP/"raven_chat_bridge/raven_message_guard.py").read_text())
    fixture=ast.parse((Path(__file__).with_name("fixtures")/"pinned_send_batch.py.fixture").read_text())
    guard=next(node for node in source.body if isinstance(node,ast.FunctionDef) and node.name=="send_message_with_attachments")
    native=next(node for node in fixture.body if isinstance(node,ast.FunctionDef) and node.name=="send_message_with_attachments")
    assert guard.args.args[-1].arg=='library_selection_token' and guard.args.defaults[-1].value is None
    guard.args.args.pop();guard.args.defaults.pop()
    assert ast.unparse(guard.args)==ast.unparse(native.args)
    hooks=runpy.run_path(str(APP/"raven_chat_bridge/hooks.py"))
    assert hooks["override_whitelisted_methods"]["raven.api.raven_message.send_message_with_attachments"]=="raven_chat_bridge.raven_message_guard.send_message_with_attachments"


def test_selection_token_rejects_original_composer_before_native_write(isolated):
    with pytest.raises(ValueError,match='selection tokens'):
        isolated.guard.send_message_with_attachments(channel_id='thread-a',content='new',client_id='fresh',library_selection_token='token')
    assert isolated.writes==[] and isolated.reads==[]


def test_selection_token_reaches_only_supported_extended_composer(isolated,monkeypatch):
    received=[]
    original=isolated.native.send_message_with_attachments
    def extended(channel_id,content=None,files=None,client_id=None,is_reply=False,linked_message=None,send_silently=False,link_doctype=None,link_document=None,library_selection_token=None):
        received.append(library_selection_token)
        return original(channel_id,content,files,client_id,is_reply,linked_message,send_silently,link_doctype,link_document)
    monkeypatch.setattr(isolated.native,'send_message_with_attachments',extended)
    isolated.guard.send_message_with_attachments(channel_id='thread-a',content='new',client_id='fresh',library_selection_token='token')
    assert received==['token'] and len(isolated.writes)==1


def test_selection_token_rejects_permissive_unknown_native_signature(isolated,monkeypatch):
    def unknown(**kwargs):raise AssertionError('must reject before native write')
    monkeypatch.setattr(isolated.native,'send_message_with_attachments',unknown)
    with pytest.raises(ValueError,match='incompatible'):
        isolated.guard.send_message_with_attachments(channel_id='thread-a',content='new',library_selection_token='token')
    assert isolated.writes==[]


def test_display_cache_invalidates_native_user_list_and_document_only_after_commit(isolated):
    module=importlib.import_module("raven_chat_bridge.provisioning")
    module._sync_student_bot_display(isolated.bots["bot-a"],A)
    assert isolated.cache_invalidations == []
    assert len(isolated.after_commit)==1
    isolated.after_commit[0]()
    assert isolated.cache_invalidations==[("Raven User","bot-user-a"),"native-users-list"]
