"""IDs-only native dirty ledger and fair bounded Full academic reconciliation.

No student identity, no native mutation, no GPU and no HTTP in doc hooks. Dirty
leases commit before native reads; final apply takes Course->Source->Event->Dirty.
"""
import json
import time
from urllib.parse import unquote, urlsplit

import frappe

from . import config, storage, full_sources as sources, full_academic as academic
from . import full_academic_outbox as outbox, full_native_control as control
from . import v21_models as m, v21_rules as r

DIRTY=control.DIRTY
NATIVE=frozenset({'LMS Course','Course Chapter','Course Lesson','Chapter Reference','Lesson Reference','File'})
PAGE=20
LEASE_MS=30000
NOTICE_KEYS=frozenset({'native_doctype','native_name','event','course_hint','lesson_hint','parent_hint','origin'})


def enabled():
    return config.full_academic_sync_enabled()


def notify(doc,method=None):
    """Called inside the real native writer transaction; failures abort that TX."""
    if not enabled():return
    if doc.doctype not in NATIVE or method not in {'after_insert','on_update','on_trash'}:control.deny()
    name=sources.native_name(doc.name)
    notice={'native_doctype':doc.doctype,'native_name':name,'event':method,'course_hint':'','lesson_hint':'','parent_hint':'','origin':'native-hook'}
    if doc.doctype=='Course Lesson':notice['lesson_hint']=name
    elif doc.doctype=='Lesson Reference':
        notice['lesson_hint']=sources.native_name(doc.lesson);notice['parent_hint']=sources.native_name(doc.parent)
    elif doc.doctype=='Chapter Reference':notice['parent_hint']=sources.native_name(doc.parent)
    elif doc.doctype=='File' and getattr(doc,'attached_to_doctype',None)=='Course Lesson':
        notice['lesson_hint']=sources.native_name(doc.attached_to_name)
    key=storage.identity('full-academic-dirty',config.site(),doc.doctype,name)
    found=control.rows(DIRTY,{'name':key},['name'],1)
    if found:
        row=frappe.get_doc(DIRTY,key,for_update=True)
        control.save(row,notice_json=r.canonical_json(notice).decode(),revision=row.revision+1,
            state='pending',lease_until_ms=0,fence=row.fence+1,attempts=0,safe_code='')
    else:
        storage.insert(DIRTY,key,site=config.site(),record_kind='target',native_doctype=doc.doctype,native_name=name,
            notice_json=r.canonical_json(notice).decode(),revision=1,state='pending',fence=0,attempts=0,
            lease_until_ms=0,next_eligible_ms=0,expires_at_ms=0,cursor='',safe_code='')
    # File WITHOUT attachment still dirties discovery: a public-rendered href may
    # link it. Never discard it solely for lacking attached_to_doctype/name.
    frappe.enqueue('raven_chat_bridge.full_academic_sync.tick',queue=config.queue(),timeout=30,
        enqueue_after_commit=True,job_id='full-academic-dirty:'+key,deduplicate=True)


def _cursor(kind):
    name=storage.identity('full-academic-discovery',config.site(),kind)
    storage.begin_fresh()
    found=control.rows(DIRTY,{'name':name},['name'],1)
    if not found:
        row=storage.insert(DIRTY,name,site=config.site(),record_kind=kind,native_doctype='',native_name='',notice_json='{}',
            revision=1,state='pending',fence=0,attempts=0,lease_until_ms=0,next_eligible_ms=0,expires_at_ms=0,cursor='',safe_code='')
    else:row=frappe.get_doc(DIRTY,name,for_update=True)
    now=storage.now_ms()
    if row.lease_until_ms>now or row.next_eligible_ms>now:
        storage.release_connection();return None
    control.save(row,state='claimed',fence=row.fence+1,lease_until_ms=now+LEASE_MS)
    lease=(row.name,row.fence,row.revision,row.cursor)
    storage.release_connection()
    return lease


def _finish(lease,*,cursor=None,state='clean',code=''):
    storage.begin_fresh()
    row=frappe.get_doc(DIRTY,lease[0],for_update=True)
    if row.fence!=lease[1] or row.revision!=lease[2] or row.state!='claimed' or storage.now_ms()>=row.lease_until_ms:control.deny()
    values={'state':state,'lease_until_ms':0,'safe_code':code}
    if cursor is not None:values['cursor']=cursor
    control.save(row,**values);storage.release_connection()


def _root(lesson):
    refs=sources.rows('Lesson Reference',{'lesson':lesson},sorted(sources.NATIVE_FIELDS['Lesson Reference']),1)
    if len(refs)!=1:control.deny()
    chapter=sources.native_name(refs[0]['parent'])
    parents=sources.rows('Chapter Reference',{'chapter':chapter},sorted(sources.NATIVE_FIELDS['Chapter Reference']),1)
    if len(parents)!=1:control.deny()
    return sources.native_name(parents[0]['parent'])


def _selectors(course,lesson,*,notice=None):
    storage.begin_fresh()
    try:
        result=[]
        try:
            graph=sources.graph(course,lesson)
            public=academic._public_row(graph)
        except sources.SourceDenied:
            graph=None;public=None
        # Retain the complete trusted old-source set BEFORE URL lookup. A deleted
        # native File can no longer be rediscovered by its old href.
        known=frappe.db.get_values(sources.SOURCE,filters={'site':config.site(),'native_course':course,
            'native_lesson':lesson,'kind':['in',['text','pdf']]},fieldname=['kind','native_name','resource_json'],
            as_dict=True,for_update=False,cache=False,order_by=None,limit=outbox.MAX_SOURCES+1)
        if len(known)>outbox.MAX_SOURCES:control.deny()
        known_files={row['native_name'] for row in known if row['kind']=='pdf' and row['resource_json']}
        confirmed_file_delete=False
        if (type(notice) is dict and set(notice)==NOTICE_KEYS and notice['origin']=='native-hook'
                and notice['native_doctype']=='File' and notice['event']=='on_trash'
                and notice['native_name'] in known_files and notice['lesson_hint'] in {'',lesson}):
            absent=frappe.db.get_values('File',filters={'name':notice['native_name']},fieldname=['name'],
                as_dict=True,for_update=True,cache=False,order_by=None,limit=2)
            if len(absent)>1:control.deny()
            confirmed_file_delete=not absent
        try:
            if public is not None:
                _,text=academic.canonical_public(public)
                if text:result.append({'course':course,'lesson':lesson})
        except sources.SourceDenied:
            pass
        urls=academic.rendered_public_urls(public) if public is not None else []
        candidates=[]
        for url in sorted(urls):
            parsed=urlsplit(url);path=unquote(parsed.path)
            # Ordinary hyperlinks and native images are not PDF sources. The
            # C4a public renderer still exclusively determines which links exist.
            if parsed.scheme or parsed.netloc or not path.lower().endswith('.pdf'):continue
            if not path.startswith(('/private/files/','/files/')):continue
            if parsed.query or parsed.fragment:control.deny()
            candidates.append(url)
        if len(candidates)>outbox.MAX_SOURCES:control.deny()
        for url in candidates:
            found=frappe.db.get_values('File',filters={'file_url':url},fieldname=['name'],as_dict=True,
                for_update=True,cache=False,order_by=None,limit=3)
            if not found:
                # Only an exact known File deletion notice + current absence
                # explains a missing href. Zero rows alone grants no withdrawal.
                if confirmed_file_delete:continue
                control.deny()
            if len(found)!=1:control.deny()
            row,path=academic._file(graph,found[0]['name'],public)
            result.append({'course':course,'lesson':lesson,'file':row['name']})
        for row in known:
            if not row['resource_json']:continue
            item={'course':course,'lesson':lesson}
            if row['kind']=='pdf':item['file']=row['native_name']
            if item not in result:result.append(item)
        if not result or len(result)>outbox.MAX_SOURCES:control.deny()
        return outbox.selectors(result)
    finally:storage.release_connection()


def _known(doctype,name):
    # Nonlocking own pointers, released before any native primary Course reads.
    storage.begin_fresh()
    filters={'site':config.site(),'kind':['in',['text','pdf']]}
    if doctype=='Course Lesson':filters['native_lesson']=name
    elif doctype=='LMS Course':filters['native_course']=name
    elif doctype=='File':filters.update(kind='pdf',native_name=name)
    else:
        storage.release_connection();return []
    found=frappe.db.get_values(sources.SOURCE,filters=filters,fieldname=['native_course','native_lesson'],
        as_dict=True,for_update=False,cache=False,order_by=None,limit=9)
    if len(found)>8:control.deny()
    storage.release_connection()
    return sorted({(row['native_course'],row['native_lesson']) for row in found})


def _complete_forecast(scope,prepared,notice):
    if len(prepared)>outbox.MAX_SOURCES or len(prepared)!=len(scope):return False
    if len({row['selector']['lesson'] for row in prepared})!=1:return False
    if not any(row['withdrawal'] for row in prepared):return True
    # Automatic destructive change only for a real single-lesson hook and the
    # complete matching known-source set. Discovery cannot fabricate a notice.
    if type(notice) is not dict or set(notice)!=NOTICE_KEYS:return False
    if notice['origin']!='native-hook' or notice['native_doctype'] not in {'Course Lesson','Lesson Reference','File'}:return False
    lesson=prepared[0]['selector']['lesson']
    matches=notice['lesson_hint']==lesson
    if notice['native_doctype']=='File' and not notice['lesson_hint']:
        matches=any(row['selector'].get('file')==notice['native_name'] for row in prepared)
    if not matches or notice['event'] not in {'after_insert','on_update','on_trash'}:return False
    if any(row['reason'] in {'ambiguous','cross-course'} for row in prepared if row['withdrawal']):return False
    known=_known('Course Lesson',lesson)
    if len(known)!=1 or known[0]!=(prepared[0]['selector']['course'],lesson):return False
    # _selectors already unions every known resource with current rendered refs.
    return True


def reconcile_lesson(course,lesson,*,lease=None,notice=None):
    scope=_selectors(course,lesson,notice=notice)
    _,prepared,digest,total=outbox.prepare(scope)
    # A File unlinked from a still-valid rendered public lesson is a confirmed
    # missing source, not an arbitrary malformed-source exception. Do not relax
    # ambiguous/cross-course native graphs, private metadata or unknown blocks.
    changed=False
    for item in prepared:
        if not (item['missing'] and item['reason']=='ambiguous' and 'file' in item['selector']):continue
        storage.begin_fresh()
        try:
            graph=sources.graph(course,lesson)
            public=academic._public_row(graph)
            file_rows=frappe.db.get_values('File',filters={'name':item['selector']['file']},fieldname=['name','file_url'],
                as_dict=True,for_update=True,cache=False,order_by=None,limit=2)
            if len(file_rows)>1:control.deny()
            if len(file_rows)==1 and file_rows[0]['file_url'] not in academic.rendered_public_urls(public):
                item['reason']='missing';changed=True
        finally:storage.release_connection()
    if changed:
        public=[{key:value for key,value in item.items() if key!='content'} for item in prepared]
        digest=outbox.policy.opaque('full-academic-preview-v1',r.canonical_json(public).decode())
    if not _complete_forecast(scope,prepared,notice):
        if lease:_finish(lease,state='needs-confirmation',code='mass-withdrawal')
        return False
    outbox.apply_automatic(scope,prepared,digest,lease=lease,notice=notice)
    return True


def _target():
    storage.begin_fresh()
    found=frappe.db.get_values(DIRTY,filters={'site':config.site(),'record_kind':'target',
        'state':['in',['pending','claimed']],'lease_until_ms':['<=',storage.now_ms()]},fieldname=['name'],
        as_dict=True,for_update=False,cache=False,order_by='modified asc',limit=1)
    if not found:storage.release_connection();return
    row=frappe.get_doc(DIRTY,found[0]['name'],for_update=True)
    if row.state not in {'pending','claimed'} or row.lease_until_ms>storage.now_ms():control.deny()
    if row.attempts>=3:
        control.save(row,state='blocked',lease_until_ms=0,safe_code='budget');storage.release_connection();return
    control.save(row,state='claimed',fence=row.fence+1,attempts=row.attempts+1,lease_until_ms=storage.now_ms()+LEASE_MS)
    lease=(row.name,row.fence,row.revision,'');notice=r.parse_json(row.notice_json.encode(),maximum_bytes=2048)
    doctype,name=row.native_doctype,row.native_name
    storage.release_connection()
    candidates=_known(doctype,name)
    if notice['lesson_hint']:
        for item in _known('Course Lesson',notice['lesson_hint']):
            if item not in candidates:candidates.append(item)
        storage.begin_fresh()
        try:
            root=_root(notice['lesson_hint'])
            if (root,notice['lesson_hint']) not in candidates:candidates.append((root,notice['lesson_hint']))
        except (sources.SourceDenied,frappe.PermissionError):
            pass
        finally:storage.release_connection()
    if len(candidates)!=1:
        _finish(lease,state='needs-confirmation',code='scope');return
    reconcile_lesson(*candidates[0],lease=lease,notice=notice)


def _discover(kind):
    lease=_cursor(kind)
    if lease is None:return
    storage.begin_fresh()
    cursor=None;name=None
    try:
        if kind=='discovery':
            filters={'name':['>',lease[3]]} if lease[3] else {}
            found=frappe.db.get_values('Course Lesson',filters=filters,fieldname=['name'],as_dict=True,
                for_update=False,cache=False,order_by='name asc',limit=PAGE+1)
            # One CPU lesson per tick; PAGE+sentinel is a bounded discovery
            # window, not permission to advance past unprocessed candidates.
            if not found:
                storage.release_connection();_finish(lease,cursor='');return
            name=sources.native_name(found[0]['name']);cursor=name
            root=_root(name)
        else:
            filters={'site':config.site(),'kind':['in',['text','pdf']]}
            if lease[3]:filters['alias']=['>',lease[3]]
            found=frappe.db.get_values(sources.SOURCE,filters=filters,
                fieldname=['alias','native_course','native_lesson'],as_dict=True,
                for_update=False,cache=False,order_by='alias asc',limit=PAGE+1)
            if not found:
                storage.release_connection();_finish(lease,cursor='');return
            root,name,cursor=found[0]['native_course'],found[0]['native_lesson'],found[0]['alias']
        storage.release_connection()
        reconcile_lesson(root,name)
        _finish(lease,cursor=cursor)
    except (sources.SourceDenied,frappe.PermissionError):
        frappe.db.rollback();storage.release_connection()
        # Keep a bounded blocked observation, then advance only past the one
        # actually projected row. No deletion authority and no starvation.
        if name is not None:_blocked_observation(name)
        _finish(lease,cursor=cursor,state='pending' if cursor is not None else 'needs-confirmation',code='scope')


def _blocked_observation(lesson):
    storage.begin_fresh()
    key=storage.identity('full-academic-dirty',config.site(),'Course Lesson',lesson)
    if not control.rows(DIRTY,{'name':key},['name'],1):
        notice={'native_doctype':'Course Lesson','native_name':lesson,'event':'observed','origin':'discovery',
            'course_hint':'','lesson_hint':lesson,'parent_hint':''}
        storage.insert(DIRTY,key,site=config.site(),record_kind='target',native_doctype='Course Lesson',native_name=lesson,
            notice_json=r.canonical_json(notice).decode(),revision=1,state='blocked',fence=0,attempts=0,
            lease_until_ms=0,next_eligible_ms=0,expires_at_ms=0,cursor='',safe_code='scope')
    storage.release_connection()


def tick():
    if not enabled():return
    # Fair independent quotas: a noisy target can never starve discovery or
    # reconciliation. Bounded work, no automatic paid retry and no live writes
    # to LMS. Errors are fixed safe codes and preserve the dirty evidence.
    for operation in (_target,lambda:_discover('discovery'),lambda:_discover('reconcile')):
        try:operation()
        except Exception:
            frappe.db.rollback();storage.release_connection()


def validate_dirty(doc):
    control.validate_ledger(doc)
    if doc.record_kind not in {'target','discovery','reconcile'} or doc.state not in {'pending','claimed','clean','needs-confirmation','blocked'}:control.deny()
    if doc.record_kind=='target':
        if doc.native_doctype not in NATIVE:sources.need(False)
        sources.native_name(doc.native_name)
        notice=r.parse_json(doc.notice_json.encode(),maximum_bytes=2048)
        if type(notice) is not dict or set(notice)!=NOTICE_KEYS or notice['native_doctype']!=doc.native_doctype or notice['native_name']!=doc.native_name:control.deny()
    before=doc.get_doc_before_save()
    if before:
        if any(doc.get(key)!=before.get(key) for key in ('site','record_kind','native_doctype','native_name')):control.deny()
        if doc.revision<before.revision or doc.fence<before.fence:control.deny()
