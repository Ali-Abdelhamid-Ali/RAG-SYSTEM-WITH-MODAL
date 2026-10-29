"""Portable metadata-only capability tests: actual bridge code, ORM/HTTP fakes.
Cross-simulator RFC/SQLite joins remain separate integration proofs; this file
requires no monorepo, simulator checkout, server, or local cache.
"""
import copy
import json
from pathlib import Path
import types

import pytest

from test_lms_sync_notify import _module, _queue, _execute, _doc, _keyring, _audit, _SITE


def manifest():
    def node(kind, name, parent_kind, parent):
        return dict(doctype=kind, name=name, parent_doctype=parent_kind, parent=parent, events=['insert','update','delete'])
    return dict(version=1,site=_SITE,course='course-1',targets=[
        node('LMS Course','course-1',None,None),node('Course Chapter','chapter-1','LMS Course','course-1'),
        node('Course Lesson','lesson-1','Course Chapter','chapter-1'),
        dict(node('File','file-1','Course Lesson','lesson-1'),field='content',file_name='lesson.pdf',file_url='/private/files/lesson.pdf')])


@pytest.fixture
def scoped(monkeypatch,tmp_path):
    module=_module(monkeypatch,tmp_path,raven_chat_bridge_pilot_enabled=True,raven_chat_bridge_pilot_site=_SITE,
        raven_chat_bridge_pilot_user='exact-pilot-user',raven_chat_bridge_pilot_phase='bound',raven_chat_bridge_pilot_course='course-1',
        raven_chat_bridge_notice_simulation_enabled=True,raven_chat_bridge_pilot_notice_enabled=True,raven_chat_bridge_pilot_notice_manifest=manifest())
    _keyring(tmp_path/'library.json',purpose='library-admin')
    docs={
        ('LMS Course','course-1'):_doc('LMS Course','course-1',published=0,upcoming=1),
        ('Course Chapter','chapter-1'):_doc('Course Chapter','chapter-1',course='course-1',is_scorm_package=0),
        ('Course Lesson','lesson-1'):_doc('Course Lesson','lesson-1',course='course-1',chapter='chapter-1',is_scorm_package=0),
        ('File','file-1'):_doc('File','file-1',attached_to_doctype='Course Lesson',attached_to_name='lesson-1',attached_to_field='content',file_name='lesson.pdf',file_url='/private/files/lesson.pdf',is_private=1),
    }
    queries=[]
    def get_all(kind,**kw):
        queries.append((kind,kw))
        assert not {'body','content','instructor_content','instructor_notes'} & set(kw['fields'])
        if kind=='User':return []
        if kind=='Lesson Reference':
            lesson=docs.get(('Course Lesson',kw['filters']['lesson']))
            return [{'parent':lesson.chapter,'lesson':lesson.name}] if lesson else []
        row=docs.get((kind,kw['filters']['name']))
        return [{field:getattr(row,field,None) for field in kw['fields']}] if row else []
    module.frappe.get_all=get_all
    queued=_queue(module,active=set());sent=[]
    scope=module.notice_scope
    def receipt(notice):
        current=scope.snapshot()
        return dict(accepted=True,test_only=True,status='accepted',duplicate=False,scope_sha256=current['sha256'],notice_id=scope.notice_manifest.digest({'scope_sha256':current['sha256'],'notice':notice}))
    def post(url,**kw):
        sent.append(dict(url=url,**kw));notice=json.loads(kw['data'])
        return types.SimpleNamespace(status_code=202,json=lambda:receipt(notice))
    monkeypatch.setattr(module.requests,'post',post)
    return types.SimpleNamespace(module=module,docs=docs,queries=queries,queued=queued,sent=sent,receipt=receipt)


def fire(scoped,kind='File',event='on_update'):
    name={'File':'file-1','LMS Course':'course-1','Course Chapter':'chapter-1','Course Lesson':'lesson-1'}[kind]
    fn=scoped.module.enqueue_lms_file_notice if kind=='File' else scoped.module.enqueue_lms_content_notice
    fn(scoped.docs[(kind,name)],event)


def test_hook_commit_worker_sends_only_scoped_signed_notice_and_receipt(scoped):
    fire(scoped)
    assert scoped.queued==[] and scoped.sent==[]
    scoped.module.frappe.db.commit()
    assert len(scoped.queued)==1 and set(scoped.queued[0]['kwargs'])=={'notice','scope_stamp'}
    _execute(scoped.module,scoped.queued[0])
    assert len(scoped.sent)==1
    sent=scoped.sent[0]
    assert set(json.loads(sent['data']))=={'doctype','name','event','modified'}
    assert 'signature' in {name.lower() for name in sent['headers']}
    assert all(kind not in {'User','Student','LMS Enrollment'} for kind,_ in scoped.queries)


@pytest.mark.parametrize('kind',['LMS Course','Course Chapter','Course Lesson','File'])
def test_delete_tombstone_survives_removed_metadata_without_postdelete_lookup(scoped,kind):
    fire(scoped,kind,'on_trash')
    scoped.module.frappe.db.commit()
    assert len(scoped.queued)==1
    scoped.docs.clear();scoped.queries.clear()
    _execute(scoped.module,scoped.queued[0])
    assert len(scoped.sent)==1 and scoped.queries==[]


def test_unpublish_hint_does_not_grant_student_read(scoped):
    fire(scoped,'LMS Course')  # fixture course is already published=0/upcoming=1
    scoped.module.frappe.db.commit();_execute(scoped.module,scoped.queued[0])
    assert len(scoped.sent)==1
    with pytest.raises(PermissionError):scoped.module.pilot_scope.require_lms()


@pytest.mark.parametrize('value',[False,'true',1,None,{}])
def test_disabled_or_malformed_optin_is_zero_queue_zero_http(scoped,value):
    scoped.module.frappe.conf['raven_chat_bridge_pilot_notice_enabled']=value
    fire(scoped);scoped.module.frappe.db.commit()
    assert scoped.queued==[] and scoped.sent==[] and scoped.queries==[]


def test_default_optin_is_off(scoped):
    del scoped.module.frappe.conf['raven_chat_bridge_pilot_notice_enabled']
    fire(scoped);scoped.module.frappe.db.commit()
    assert scoped.queued==[] and scoped.sent==[]


@pytest.mark.parametrize('mutation',['instructor','sidebar','foreign_parent','foreign_url','wrong_course','unknown_id'])
def test_foreign_instructor_or_unlisted_file_is_denied_before_body_or_network(scoped,mutation):
    row=scoped.docs[('File','file-1')]
    if mutation=='instructor':row.attached_to_field='instructor_content'
    elif mutation=='sidebar':row.attached_to_field=None
    elif mutation=='foreign_parent':row.attached_to_name='other-lesson'
    elif mutation=='foreign_url':row.file_url='/private/files/other.pdf'
    elif mutation=='wrong_course':scoped.docs[('Course Lesson','lesson-1')].course='other-course'
    else:row.name='other-file'
    fire(scoped);scoped.module.frappe.db.commit()
    assert scoped.queued==[] and scoped.sent==[]


def test_updates_recheck_full_parent_tuple_after_queue(scoped):
    fire(scoped);scoped.module.frappe.db.commit()
    scoped.docs[('File','file-1')].attached_to_field='instructor_notes'
    _execute(scoped.module,scoped.queued[0])
    assert scoped.sent==[]


@pytest.mark.parametrize('change',['manifest','disabled','nonpilot','site','principal','bridge_disabled'])
def test_old_queued_job_cannot_egress_after_scope_change(scoped,change):
    fire(scoped);scoped.module.frappe.db.commit()
    conf=scoped.module.frappe.conf
    if change=='manifest':conf['raven_chat_bridge_pilot_notice_manifest']['targets'][-1]['file_url']='/private/files/new.pdf'
    elif change=='disabled':conf['raven_chat_bridge_pilot_notice_enabled']=False
    elif change=='nonpilot':conf['raven_chat_bridge_pilot_enabled']=False
    elif change=='principal':conf['raven_chat_bridge_lms_sync_principal']='different-sync@service.invalid'
    elif change=='bridge_disabled':conf['raven_chat_bridge_enabled']=False
    else:scoped.module.frappe.local.site='other-site'
    _execute(scoped.module,scoped.queued[0]);assert scoped.sent==[]


def test_missing_old_stamp_and_doc_supplied_forged_stamp_are_not_trusted(scoped):
    fire(scoped);scoped.module.frappe.db.commit()
    job=scoped.queued[0]
    scoped.module.post_lms_sync_notice(notice=job['kwargs']['notice'])
    assert scoped.sent==[]
    doc=scoped.docs[('File','file-1')];doc.scope_stamp=job['kwargs']['scope_stamp'];doc.attached_to_name='other-lesson'
    fire(scoped);scoped.module.frappe.db.commit()
    assert len(scoped.queued)==1


def test_rollback_insert_update_dedup_and_new_modified_change(scoped):
    fire(scoped);scoped.module.frappe.db.rollback();scoped.module.frappe.db.commit()
    assert scoped.queued==[]
    row=scoped.docs[('File','file-1')];row.flags.in_insert=True
    fire(scoped,event='after_insert');fire(scoped);scoped.module.frappe.db.commit()
    assert len(scoped.queued)==1 and scoped.queued[0]['kwargs']['notice']['event']=='insert'
    row.flags.in_insert=False
    fire(scoped);fire(scoped);scoped.module.frappe.db.commit()
    assert len(scoped.queued)==2
    row.modified='2026-10-12 12:31:00.000000'
    fire(scoped);scoped.module.frappe.db.commit()
    assert len(scoped.queued)==3


def test_wrong_receipt_is_not_logged_as_success(scoped,monkeypatch):
    logs=_audit(monkeypatch,scoped.module)
    monkeypatch.setattr(scoped.module.requests,'post',lambda *a,**kw:types.SimpleNamespace(status_code=202,json=lambda:{'accepted':True}))
    fire(scoped);scoped.module.frappe.db.commit();_execute(scoped.module,scoped.queued[0])
    assert any('invalid_receipt' in value for value in logs) and not any('http_202' in value for value in logs)






@pytest.mark.parametrize('change',['version','site','course','extra','empty','bound','duplicate','orphan','instructor','sidebar','remote','traversal','encoded_url','events','file_name'])
def test_portable_manifest_rejects_malformed_or_foreign_capability(scoped,change):
    value=manifest()
    if change=='version':value['version']=True
    elif change=='site':value['site']='foreign-site'
    elif change=='course':value['course']='foreign-course'
    elif change=='extra':value['wildcard']=True
    elif change=='empty':value['targets']=[]
    elif change=='bound':value['targets']=[{}]*65
    elif change=='duplicate':value['targets'].append(copy.deepcopy(value['targets'][-1]))
    elif change=='orphan':value['targets'][-1]['parent']='foreign-lesson'
    elif change=='instructor':value['targets'][-1]['field']='instructor_notes'
    elif change=='sidebar':value['targets'][-1]['field']=None
    elif change=='remote':value['targets'][-1]['file_url']='https://foreign.invalid/a.pdf'
    elif change=='traversal':value['targets'][-1]['file_url']='/private/files/../a.pdf'
    elif change=='encoded_url':value['targets'][-1]['file_url']='/private/files/%61.pdf'
    elif change=='events':value['targets'][-1]['events']=['update']*4
    else:value['targets'][-1]['file_name']='../a.pdf'
    with pytest.raises((ValueError,TypeError)):
        scoped.module.notice_scope.notice_manifest.parse_manifest(value,site=_SITE,course='course-1')


def test_portable_contract_hash_and_published_wire_receipt_shape(scoped):
    import hashlib
    root=Path(__file__).resolve().parents[1]
    contract=json.loads((root/'notice-contract.json').read_text())
    assert hashlib.sha256((root/contract['manifest_source']).read_bytes()).hexdigest()==contract['manifest_source_sha256']
    assert contract['max_targets']==scoped.module.notice_scope.notice_manifest.MAX_TARGETS==64
    assert set(contract['wire']['fields'])=={'doctype','name','event','modified'}
    assert set(contract['simulation_receipt']['fields'])=={'accepted','test_only','notice_id','scope_sha256','status','duplicate'}
