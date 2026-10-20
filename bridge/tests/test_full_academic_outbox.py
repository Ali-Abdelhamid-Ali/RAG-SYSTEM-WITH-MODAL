"""Real planning/CAS/worker helpers under a named DB double, not native proof."""
import importlib
import json
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest
from full_academic_outbox_double import academic_site, sources_site, auth_site, site, plan, confirm, body, ack, move_lesson, pdf_file  # noqa: F401


def test_preview_has_no_publish_or_withdraw_and_bound_metadata_only(academic_site,monkeypatch):
    s=academic_site
    monkeypatch.setattr(s.academic,'publish',lambda *args:pytest.fail('preview cannot publish'))
    monkeypatch.setattr(s.fs,'withdraw',lambda *args,**kw:pytest.fail('preview cannot withdraw'))
    result=plan(s)
    assert result['sources']==1 and result['withdrawals']==0 and result['preview_only'] is True
    assert result['alias_ledger_writes'] is True and result['content_grant'] is False
    assert not s.rows[s.outbox.EVENT] and not s.rows[s.outbox.TRANSFER]


@pytest.mark.parametrize('case',['guest','origin','csrf','api-token','sid-cookie','sid-row','role-loss','disabled','impersonation','owner-input','off'])
def test_operator_requires_real_fresh_native_context_not_student_or_saved_claim(academic_site,case):
    s=academic_site;f=s.f
    if case=='guest':f.session.user='Guest'
    if case=='origin':f.local.request.headers['Origin']='https://foreign.invalid'
    if case=='csrf':f.local.request.headers['X-Frappe-CSRF-Token']='wrong'
    if case=='api-token':f.local.request.headers['Authorization']='Bearer synthetic'
    if case=='sid-cookie':f.local.request.cookies['sid']='other'
    if case=='sid-row':s.rows['Sessions'].clear()
    if case=='role-loss':s.rows['Has Role'].pop('synthetic-operator-role')
    if case=='disabled':s.rows['User'][f.session.user]['enabled']=0
    if case=='impersonation':f.session.data.audit_user='another'
    if case=='owner-input':f.form_dict['owner']='forged'
    if case=='off':f.conf['assistant_full_academic_transport_enabled']=False
    f.db.commit()
    with pytest.raises(PermissionError):plan(s)
    assert not s.rows[s.outbox.EVENT]


@pytest.mark.parametrize('scope',[[],[{'course':'C','lesson':'L1'}]*9,[{'course':'C','lesson':'L1','owner':'fake'}],
    [{'course':'C','lesson':'L1'},{'course':'C','lesson':'L1'}],[{'course':'C','lesson':'other'}],
    [{'course':'C','lesson':'L1','file':'foreign-private-file'}]])
def test_scope_foreign_file_unknown_and_overflow_fail_closed(academic_site,scope):
    with pytest.raises((ValueError,PermissionError)):body(academic_site.outbox.preview(scope))
    assert not academic_site.rows[academic_site.outbox.EVENT]


def test_confirm_exact_plan_idempotent_and_no_c2_family_rows(academic_site):
    s=academic_site;p,result=confirm(s)
    assert result['events']==1 and result['index_ready'] is False
    events=deepcopy(s.rows[s.outbox.EVENT]);transfers=deepcopy(s.rows[s.outbox.TRANSFER])
    repeat=body(s.outbox.confirm(s.scope,p['plan_digest'],False))
    assert repeat==result and s.rows[s.outbox.EVENT]==events and s.rows[s.outbox.TRANSFER]==transfers
    assert not s.rows.get(s.full_sessions.EVENT,{})
    for row in [*events.values(),*transfers.values()]:
        assert not {'owner_json','family_id','data_b64','question','body','ciphertext_b64'}&set(row)


def test_changed_plan_rejects_before_publish_or_withdraw(academic_site,monkeypatch):
    s=academic_site;p=plan(s)
    s.rows['Course Lesson']['L1']['body']='changed';s.f.db.commit()
    monkeypatch.setattr(s.academic,'publish',lambda *args:pytest.fail('changed plan cannot publish'))
    monkeypatch.setattr(s.fs,'withdraw',lambda *args,**kw:pytest.fail('changed plan cannot withdraw'))
    with pytest.raises(PermissionError):s.outbox.confirm(s.scope,p['plan_digest'],True)
    assert not s.rows[s.outbox.EVENT]


def test_mass_forecast_confirmation_precedes_any_withdrawal(academic_site):
    s=academic_site;confirm(s);old=deepcopy(s.rows[s.fs.SOURCE]);move_lesson(s);s.f.db.commit()
    p=plan(s);assert p['withdrawals']==1
    with pytest.raises(PermissionError):s.outbox.confirm(s.scope,p['plan_digest'],False)
    assert all(s.rows[s.fs.SOURCE][name]==row for name,row in old.items())
    result=body(s.outbox.confirm(s.scope,p['plan_digest'],True))
    assert result['events']==1
    assert any(row['state']=='withdrawn' for row in s.rows[s.fs.SOURCE].values())


def test_apply_timeout_rolls_back_all_resource_and_event_transitions(academic_site,monkeypatch):
    s=academic_site;p=plan(s);before=deepcopy(s.rows[s.fs.SOURCE]);original=s.academic.publish
    def late(content):
        value=original(content)
        monkeypatch.setattr(s.outbox.time,'monotonic',lambda:100.0)
        return value
    ticks=iter([0.0]*100)
    monkeypatch.setattr(s.outbox.time,'monotonic',lambda:next(ticks))
    monkeypatch.setattr(s.academic,'publish',late)
    with pytest.raises(PermissionError):s.outbox.confirm(s.scope,p['plan_digest'],True)
    assert s.rows[s.fs.SOURCE]==before and not s.rows[s.outbox.EVENT] and not s.rows[s.outbox.TRANSFER]


def test_catalog_ack_does_not_ack_native_cleanup_or_index_ready(academic_site,monkeypatch):
    s=academic_site;confirm(s)
    monkeypatch.setattr(s.fs,'acknowledge_withdrawal',lambda *a,**kw:pytest.fail('transport is not cleanup'))
    monkeypatch.setattr(s.fs,'record_index_ready',lambda *a,**kw:pytest.fail('transport is not index'))
    monkeypatch.setattr(s.transport,'control',lambda request:ack(s,request))
    # Stop after event; transfer is exercised separately with actual part receipt tests.
    original=s.outbox._candidate
    monkeypatch.setattr(s.outbox,'_candidate',lambda kind:None if kind==s.outbox.TRANSFER else original(kind))
    s.outbox.tick()
    event=next(iter(s.rows[s.outbox.EVENT].values()))
    assert event['state']=='acked'
    resource=s.fs.source_row(event['source_alias'])
    assert resource['state']=='pending' and resource['indexed_version']==0


def test_claim_slot_commit_crash_and_stale_worker_fence(academic_site):
    s=academic_site;confirm(s);s.storage.begin_fresh();item=s.outbox._candidate(s.outbox.EVENT)
    first=s.outbox._claim(s.outbox.EVENT,item);name,fence=first.name,first.fence;s.storage.release_connection()
    assert s.rows[s.outbox.EVENT][name]['attempts']==1
    s.storage.begin_fresh();assert s.outbox._claim(s.outbox.EVENT,item) is None
    s.f.db.rollback()
    s.rows[s.outbox.EVENT][name]['lease_until_ms']=9999;s.f.db.commit()
    s.storage.begin_fresh();second=s.outbox._claim(s.outbox.EVENT,item);s.storage.release_connection()
    assert second.fence>fence and second.attempts==2
    with pytest.raises(PermissionError):s.outbox._finish(s.outbox.EVENT,name,fence,outcome='accepted')
    assert s.rows[s.outbox.EVENT][name]['state']=='sending'


def test_signed_retry_uses_monotonic_slots_and_original_deadline(academic_site):
    s=academic_site;confirm(s);s.storage.begin_fresh();item=s.outbox._candidate(s.outbox.EVENT)
    doc=s.outbox._claim(s.outbox.EVENT,item);s.storage.release_connection();expiry=doc.expires_at_ms
    retry=s.outbox.models.RetryDirective(mode='retry-identical-transport',remaining_attempts=1,retry_after_ms=500,automatic_paid_dispatch=False)
    s.outbox._finish(s.outbox.EVENT,doc.name,doc.fence,outcome='refused',code='unavailable',retry=retry);s.storage.release_connection()
    row=s.rows[s.outbox.EVENT][doc.name]
    assert row['attempts']==2 and row['next_eligible_ms']==10500 and row['expires_at_ms']==expiry
    assert s.outbox._candidate(s.outbox.EVENT) is None


@pytest.mark.parametrize('kind',['event','transfer'])
def test_private_doctype_guards_and_controller_retarget_refuse(academic_site,kind):
    s=academic_site;confirm(s);doctype=s.outbox.EVENT if kind=='event' else s.outbox.TRANSFER
    row=next(iter(s.rows[doctype].values()));doc=NS(**row);doc.get=lambda key:getattr(doc,key,None);doc.get_doc_before_save=lambda:None
    guard=importlib.import_module('raven_chat_bridge.doctype_guard')
    with pytest.raises(PermissionError):guard.permission(doc=doc,ptype='read',user='Administrator')
    assert guard.query_conditions(user='Administrator')=='1=0'
    with s.storage.trusted():s.outbox.validate_ledger(doc,transfer=kind=='transfer')
    doc.site='foreign.invalid'
    with s.storage.trusted(),pytest.raises(PermissionError):s.outbox.validate_ledger(doc,transfer=kind=='transfer')


def test_part_cursor_progress_commits_before_next_tick_and_never_marks_index_ready(academic_site,monkeypatch):
    s=academic_site
    # A syntactically valid synthetic PDF exceeding one actual bounded part.
    # This is portable parser exercise, never a genuine university PDF claim.
    import io
    from pypdf import PdfWriter
    pdf_file(s)
    writer=PdfWriter();writer.add_blank_page(width=72,height=72)
    writer.add_metadata({'/Subject':'Clinical '*70000})
    output=io.BytesIO();writer.write(output)
    (s.source_root/'private/files/lecture.pdf').write_bytes(output.getvalue())
    s.rows['Course Lesson']['L1']['body']='<a href="/private/files/lecture.pdf">Lecture</a>'
    s.scope=[{'course':'C','lesson':'L1','file':'PDF'}]
    s.f.db.commit();confirm(s)
    monkeypatch.setattr(s.transport,'control',lambda request:ack(s,request))
    queued=[]
    monkeypatch.setattr(s.f,'enqueue',lambda *a,**kw:queued.append((a,kw)))
    seen=[]
    def receipt(part,**kwargs):
        seen.append(part)
        return NS(outcome='accepted',refusal_code=None,retry=None)
    monkeypatch.setattr(s.transport,'put_part',receipt)
    s.outbox.tick()
    transfer=next(iter(s.rows[s.outbox.TRANSFER].values()))
    assert transfer['part_count']==2 and transfer['part_index']==1 and transfer['state']=='pending'
    assert any(kw['enqueue_after_commit'] and kw['job_id'].startswith('full-academic-progress:') for _,kw in queued)
    s.outbox.tick()
    transfer=s.rows[s.outbox.TRANSFER][transfer['name']]
    assert transfer['part_index']==2 and transfer['state']=='acked' and transfer['attempts']==0
    assert [part.part_index for part in seen]==[0,1]
    assert len(json.loads(transfer['receipts_json']))==2
    assert s.fs.source_row(transfer['source_alias'])['indexed_version']==0


def test_post_http_native_change_cancels_transfer_without_accepting_cursor(academic_site,monkeypatch):
    s=academic_site;confirm(s)
    monkeypatch.setattr(s.transport,'control',lambda request:ack(s,request))
    def changed(part,**kwargs):
        s.rows['Course Lesson']['L1']['body']='Source changed after HTTP'
        s.f.db.commit()
        return NS(outcome='accepted',refusal_code=None,retry=None)
    monkeypatch.setattr(s.transport,'put_part',changed)
    s.outbox.tick()
    row=next(iter(s.rows[s.outbox.TRANSFER].values()))
    assert row['state']=='cancelled' and row['part_index']==0 and row['receipts_json']=='[]'
    assert s.fs.source_row(row['source_alias'])['indexed_version']==0


def test_transfer_cannot_rebind_parent_catalog_even_with_same_source_identity(academic_site):
    s=academic_site;confirm(s)
    event=next(iter(s.rows[s.outbox.EVENT].values()))
    transfer=next(iter(s.rows[s.outbox.TRANSFER].values()))
    changed=json.loads(transfer['resource_json']);changed['original_sha256']='b'*64
    transfer['resource_json']=json.dumps(changed)
    event['state']='acked';s.f.db.commit()
    s.storage.begin_fresh()
    with pytest.raises((ValueError,PermissionError)):
        s.outbox._claim(s.outbox.TRANSFER,s.outbox._candidate(s.outbox.TRANSFER))
    assert transfer['part_index']==0


@pytest.mark.parametrize('change',['body','publication','placement','file'])
def test_catalog_post_http_native_change_refuses_ack_and_transfer_cursor(academic_site,monkeypatch,change):
    s=academic_site
    if change=='file':
        pdf_file(s)
        s.rows['Course Lesson']['L1']['body']='<a href="/private/files/lecture.pdf">Lecture</a>'
        s.scope=[{'course':'C','lesson':'L1','file':'PDF'}];s.f.db.commit()
    confirm(s);calls=[]
    def changed(request):
        calls.append(request)
        s.storage.release_connection()  # Model actual transport's DB/HTTP boundary.
        if change=='body':s.rows['Course Lesson']['L1']['body']='Changed during control HTTP'
        elif change=='publication':s.rows['LMS Course']['C']['published']=0
        elif change=='placement':move_lesson(s)
        else:
            with (s.source_root/'private/files/lecture.pdf').open('ab') as stream:stream.write(b'\n% changed')
        s.f.db.commit();s.storage.begin_fresh()
        return ack(s,request)
    monkeypatch.setattr(s.transport,'control',changed)
    monkeypatch.setattr(s.transport,'put_part',lambda *a,**kw:pytest.fail('changed catalog cannot transfer bytes'))
    s.outbox.tick()
    event=next(iter(s.rows[s.outbox.EVENT].values()))
    transfer=next(iter(s.rows[s.outbox.TRANSFER].values()))
    assert len(calls)==1 and event['state']=='cancelled'
    assert transfer['part_index']==0 and transfer['receipts_json']=='[]' and transfer['state']=='cancelled'
    assert s.fs.source_row(event['source_alias'])['indexed_version']==0


def test_native_course_anchor_precedes_source_wait_in_prepare_and_confirm(academic_site,monkeypatch):
    s=academic_site;anchors=set();own_source=[False];observed=[]
    original_rows=s.fs.rows;begin=s.storage.begin_fresh;release=s.storage.release_connection
    def reset_begin():
        anchors.clear();own_source[0]=False;return begin()
    def reset_release():
        result=release();anchors.clear();own_source[0]=False;return result
    def ordered(doctype,filters,fields,cap):
        if doctype=='LMS Course':
            course=filters['name']
            assert not own_source[0] or course in anchors, 'Source cannot wait for an unheld native Course'
            anchors.add(course);observed.append(('native',course))
        elif doctype==s.fs.SOURCE:
            own_source[0]=True;observed.append(('source',filters.get('alias',filters.get('name'))))
        return original_rows(doctype,filters,fields,cap)
    monkeypatch.setattr(s.storage,'begin_fresh',reset_begin)
    monkeypatch.setattr(s.storage,'release_connection',reset_release)
    monkeypatch.setattr(s.fs,'rows',ordered)
    confirm(s)
    assert any(kind=='source' for kind,value in observed)
    assert next(kind for kind,value in observed)=='native'
    # These ports represent transaction ordering only, not InnoDB scheduling proof.


def test_batch_anchors_are_sorted_deduplicated_and_before_source_rows(academic_site,monkeypatch):
    s=academic_site;seen=[];original=s.fs.rows
    def read(doctype,filters,fields,cap):
        assert doctype=='LMS Course' and fields==sorted(s.fs.NATIVE_FIELDS['LMS Course']) and cap==1
        seen.append(filters['name']);return original(doctype,filters,fields,cap)
    monkeypatch.setattr(s.fs,'rows',read)
    s.outbox._anchor_courses([{'course':'Z','lesson':'LZ'},{'course':'C','lesson':'L1'},{'course':'Z','lesson':'LZ'}])
    assert seen==['C','Z']
