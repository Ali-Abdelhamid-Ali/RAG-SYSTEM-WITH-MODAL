"""Production contract vs explicit synthetic simulation; no HTTP/native runtime."""
import importlib
import types
import pytest
from test_student_isolation import isolated
from test_scoped_notices import scoped

@pytest.mark.parametrize('prefix',['course/','lms-course/'])
def test_lesson_aliases_are_preserved_for_server_authorization(isolated,prefix):
    module=importlib.import_module('raven_chat_bridge.library_selection')
    result=module._selection_from_browser(prefix+'a'*64,['chapter:a'],[],['lesson:b','lesson:a'])
    assert result=={'course_ref':prefix+'a'*64,'chapter_refs':['chapter:a'],
        'private_resource_ids':[],'lesson_refs':['lesson:a','lesson:b']}
    assert module._validate_selection(result)==result
    legacy=module._selection_from_browser(prefix+'a'*64,['chapter:a'],[])
    assert 'lesson_refs' not in legacy
    assert module._validate_selection({'courses':[result]})=={'courses':[result]}

@pytest.mark.parametrize('lessons',[['same','same'],['x']*51,['bad\nlesson'],[1]])
def test_invalid_lesson_alias_shape_denied(isolated,lessons):
    module=importlib.import_module('raven_chat_bridge.library_selection')
    with pytest.raises(ValueError):module._selection_from_browser('course/'+'a'*64,[],[],lessons)


def response(body,status=202):return types.SimpleNamespace(status_code=status,json=lambda:body)


def test_production_receipt_is_durable_acceptance_only_not_simulation(scoped):
    scope=scoped.module.notice_scope;scope.frappe.conf['raven_chat_bridge_notice_simulation_enabled']=False
    scope.check_receipt(response({'accepted':True}),{},scope.snapshot())
    scope.check_receipt(response({'accepted':True}),{},None)
    for body in ({'accepted':False},{'accepted':1},{'accepted':True,'test_only':True}):
        with pytest.raises(PermissionError):scope.check_receipt(response(body),{},scope.snapshot())
    with pytest.raises(PermissionError):scope.check_receipt(response({'accepted':True},200),{},scope.snapshot())


def test_simulation_requires_explicit_pilot_and_reserved_site(scoped):
    scope=scoped.module.notice_scope
    notice={'doctype':'File','name':'file-1','event':'update','modified':'2026-10-16T00:00:00Z'}
    current=scope.snapshot();receipt=scoped.receipt(notice)
    scope.check_receipt(response(receipt),notice,current)
    scope.frappe.local.site='university.example.org'
    with pytest.raises(PermissionError):scope.check_receipt(response(receipt),notice,current)
    scope.frappe.local.site='raven.localhost';scope.frappe.conf['raven_chat_bridge_pilot_enabled']=False
    with pytest.raises(PermissionError):scope.check_receipt(response(receipt),notice,current)

@pytest.mark.parametrize('flag',['true',1,None])
def test_receipt_mode_malformed_denied(scoped,flag):
    scope=scoped.module.notice_scope;scope.frappe.conf['raven_chat_bridge_notice_simulation_enabled']=flag
    with pytest.raises(PermissionError):scope.check_receipt(response({'accepted':True}),{},None)
