"""IDs-only writer notices and bounded discovery; no native concurrency/index proof."""
import json
from types import SimpleNamespace as NS
import pytest
from full_checkpoint_double import checkpoint_site, sources_site, auth_site, site, source_ready  # noqa: F401


def enable(s):
    s.f.conf.update(assistant_full_academic_transport_enabled=True,assistant_full_academic_sync_enabled=True)
    s.enqueued=[];s.f.enqueue=lambda *args,**kwargs:s.enqueued.append((args,kwargs))


def test_dirty_hook_default_off_preserves_no_new_ledger(checkpoint_site):
    s=checkpoint_site
    s.sync.notify(NS(doctype='Course Lesson',name='L1'),'on_update')
    assert not s.rows[s.c.DIRTY]


@pytest.mark.parametrize('doctype',['LMS Course','Course Chapter','Course Lesson','Chapter Reference','Lesson Reference','File'])
def test_native_notice_contains_ids_only_and_enqueues_after_commit(checkpoint_site,doctype):
    s=checkpoint_site;enable(s)
    doc=NS(doctype=doctype,name='native-id',lesson='L1',parent='CH',attached_to_doctype='Course Lesson',attached_to_name='L1',
        body='NEVER_CONTENT_CANARY',text='NEVER_CONTENT_CANARY')
    before=len([x for x in s.trace if x[0]=='commit'])
    s.sync.notify(doc,'on_update')
    row=next(iter(s.rows[s.c.DIRTY].values()));notice=json.loads(row['notice_json'])
    assert set(notice)==s.sync.NOTICE_KEYS and notice['origin']=='native-hook'
    assert 'NEVER_CONTENT_CANARY' not in json.dumps(row)
    assert len(s.enqueued)==1 and s.enqueued[0][1]['enqueue_after_commit'] is True
    assert len([x for x in s.trace if x[0]=='commit'])==before
    assert not s.rows['Assistant Full Academic Event']


def test_unattached_file_is_not_silently_lost(checkpoint_site):
    s=checkpoint_site;enable(s)
    s.sync.notify(NS(doctype='File',name='loose-pdf',attached_to_doctype=None,attached_to_name=None),'on_trash')
    notice=json.loads(next(iter(s.rows[s.c.DIRTY].values()))['notice_json'])
    assert notice['native_name']=='loose-pdf' and notice['lesson_hint']==''


def test_repeated_notice_advances_revision_and_fences_claim_without_http(checkpoint_site):
    s=checkpoint_site;enable(s);doc=NS(doctype='Course Lesson',name='L1')
    s.sync.notify(doc,'on_update');s.f.db.commit()
    name=next(iter(s.rows[s.c.DIRTY]));before=dict(s.rows[s.c.DIRTY][name])
    s.sync.notify(doc,'on_trash')
    current=s.rows[s.c.DIRTY][name]
    assert current['revision']==before['revision']+1 and current['fence']==before['fence']+1
    assert current['state']=='pending' and current['attempts']==0 and current['lease_until_ms']==0
    assert not s.peer_calls


def test_fair_tick_runs_three_separate_bounded_quotas(checkpoint_site,monkeypatch):
    s=checkpoint_site;enable(s);calls=[]
    monkeypatch.setattr(s.sync,'_target',lambda:calls.append('target'))
    monkeypatch.setattr(s.sync,'_discover',lambda kind:calls.append(kind))
    s.sync.tick()
    assert calls==['target','discovery','reconcile']


def test_discovery_failure_cannot_starve_reconcile_quota(checkpoint_site,monkeypatch):
    s=checkpoint_site;enable(s);calls=[]
    monkeypatch.setattr(s.sync,'_target',lambda:(_ for _ in ()).throw(s.f.PermissionError()))
    monkeypatch.setattr(s.sync,'_discover',lambda kind:calls.append(kind))
    s.sync.tick()
    assert calls==['discovery','reconcile']


def test_forecast_destructive_path_requires_exact_native_notice_and_complete_one_lesson(checkpoint_site):
    s=checkpoint_site;source_ready(s)
    scope=[{'course':'C','lesson':'L1'}]
    prepared=[{'selector':scope[0],'withdrawal':True,'reason':'placement-changed'}]
    notice={'native_doctype':'Course Lesson','native_name':'L1','event':'on_update','course_hint':'',
        'lesson_hint':'L1','parent_hint':'','origin':'native-hook'}
    assert s.sync._complete_forecast(scope,prepared,notice)
    for changed in ({'origin':'discovery'},{'lesson_hint':'foreign'},{'native_doctype':'LMS Course'},{'event':'unknown'}):
        assert not s.sync._complete_forecast(scope,prepared,notice|changed)
    assert not s.sync._complete_forecast(scope,prepared,notice|{'extra':'not-allowed'})
    assert not s.sync._complete_forecast(scope,prepared*9,notice)
    for reason in ('ambiguous','cross-course'):
        assert not s.sync._complete_forecast(scope,[prepared[0]|{'reason':reason}],notice)


def test_old_dirty_claim_cannot_finish_after_new_native_notice(checkpoint_site):
    s=checkpoint_site;enable(s)
    lease=s.sync._cursor('discovery');row=s.rows[s.c.DIRTY][lease[0]]
    row['fence']+=1;s.f.db.commit()
    with pytest.raises(s.f.PermissionError):s.sync._finish(lease,cursor='L1')
    assert s.rows[s.c.DIRTY][lease[0]]['cursor']==''


def test_catalog_and_part_ack_do_not_make_index_ready(checkpoint_site,monkeypatch):
    s=checkpoint_site;enable(s);outbox=s.sync.outbox;calls=[]
    scope=s.sync._selectors('C','L1')
    assert scope==[{'course':'C','lesson':'L1'}]
    _,prepared,digest,_=outbox.prepare(scope)
    outbox.apply_automatic(scope,prepared,digest)
    def catalog(request):
        calls.append('catalog')
        # Explicit HTTP port double for bookkeeping; actual SDK is a different suite.
        return s.c.m.FullResponse(**s.c.F,domain='control.response',direction='rag-to-native',site=request.site,
            purpose='library-admin',owner=None,channel_id=None,poll_nonce=request.poll_nonce,
            request_digest=s.c.r.wire_digest(request),events=[],acks=[{'event_id':event.event_id,
                'idempotency_key':event.idempotency_key,'outcome':'accepted','refusal_code':None,
                'retry':{'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False}} for event in request.events])
    def part_ack(part,**kwargs):
        calls.append('part')
        return s.c.m.AcademicPartReceipt(**s.c.F,domain='academic.part-receipt',site=part.resource.site,
            transfer_id=part.transfer_id,part_index=part.part_index,part_count=part.part_count,
            resource_digest=s.c.r.wire_digest(part.resource),part_sha256=part.part_sha256,byte_length=part.byte_length,
            request_digest=s.c.r.wire_digest(part),request_nonce='synthetic-unit-part-nonce',outcome='accepted',refusal_code=None,
            retry={'mode':'never','remaining_attempts':0,'retry_after_ms':0,'automatic_paid_dispatch':False},
            persisted=True,original_complete=False,native_ack=False,index_ready=False)
    monkeypatch.setattr(outbox.transport,'control',catalog)
    monkeypatch.setattr(outbox.transport,'put_part',part_ack)
    outbox.tick();s.f.db.commit()
    assert calls==['catalog','part']
    assert all(row['state']=='acked' for row in s.rows[outbox.EVENT].values())
    assert all(row['state']=='acked' and row['part_index']==row['part_count'] for row in s.rows[outbox.TRANSFER].values())
    row=s.rows[s.fs.SOURCE][prepared[0]['alias']]
    assert row['state']=='pending' and row['indexed_version']==0


def test_full_off_native_notice_does_not_import_full_sources_or_eye_college(site):
    import importlib
    import sys
    assert not any(name=='eye_college' or name.startswith('eye_college.') for name in sys.modules)
    notify=importlib.import_module('raven_chat_bridge.lms_sync_notify')
    notify.enqueue_lms_file_notice(NS(doctype='File',name='private-raven-file',attached_to_doctype='Raven Message'),'on_update')
    assert 'raven_chat_bridge.full_academic_sync' not in sys.modules
    assert 'raven_chat_bridge.full_sources' not in sys.modules
    assert not any(name=='eye_college' or name.startswith('eye_college.') for name in sys.modules)


def test_full_on_native_dispatch_resolves_only_exact_handler(checkpoint_site,monkeypatch):
    import importlib
    s=checkpoint_site;enable(s);calls=[]
    notify=importlib.import_module('raven_chat_bridge.lms_sync_notify')
    def exact(path):
        assert path=='raven_chat_bridge.full_academic_sync.notify'
        return lambda doc,method:calls.append((doc.name,method))
    monkeypatch.setattr(s.f,'get_attr',exact,raising=False)
    notify.enqueue_lms_content_notice(NS(doctype='Course Lesson',name='L1'),'on_update')
    assert calls==[('L1','on_update')]
    assert not s.rows.get(s.c.storage.OUTBOX,{})


def mixed_lesson(s):
    from full_checkpoint_double import pdf_file
    pdf_file(s)
    s.put('File','IMAGE',file_name='picture.png',file_url='/private/files/picture.png',is_private=1,is_folder=0)
    s.rows['Course Lesson']['L1']['body']='<p>Public lesson</p><a href="https://example.invalid/page">External</a><a href="/private/files/picture.png">Picture</a><a href="/private/files/lecture.pdf">PDF</a>'
    s.f.db.commit()


def test_text_external_nonpdf_and_valid_native_pdf_are_discovered_together(checkpoint_site):
    s=checkpoint_site;mixed_lesson(s)
    scope=s.sync._selectors('C','L1')
    assert {frozenset(row.items()) for row in scope}=={
        frozenset({'course':'C','lesson':'L1'}.items()),frozenset({'course':'C','lesson':'L1','file':'PDF'}.items())}
    file_urls=[filters['file_url'] for doctype,filters,fields,limit in s.native_reads if doctype=='File' and 'file_url' in filters]
    assert file_urls==['/private/files/lecture.pdf']


def test_exact_known_file_deletion_with_retained_href_reaches_one_tombstone(checkpoint_site):
    s=checkpoint_site;enable(s);mixed_lesson(s)
    graph=s.fs.graph('C','L1')
    s.academic.publish(s.academic.read_lesson(graph))
    old=s.academic.publish(s.academic.read_pdf(graph,'PDF')).resource
    s.sync.notify(NS(doctype='File',name='PDF',attached_to_doctype='Course Lesson',attached_to_name='L1'),'on_trash')
    s.rows['File'].pop('PDF');s.f.db.commit()
    s.sync._target()
    events=[s.c.m.ControlEvent.model_validate_json(row['event_json']) for row in s.rows[s.sync.outbox.EVENT].values()]
    tombstones=[event.payload for event in events if isinstance(event.payload,s.c.m.AcademicTombstone)]
    assert len(tombstones)==1 and tombstones[0].resource==old
    source=s.rows[s.fs.SOURCE][old.resource_id]
    assert source['state']=='withdrawn' and source['withdrawal_ack']==''
    assert source['resource_version']==old.resource_version and source['catalog_generation']>old.catalog_generation
    assert not s.peer_calls


@pytest.mark.parametrize('case',['unknown','ambiguous','query-error'])
def test_unresolved_or_failed_pdf_lookup_is_not_deletion_authority(checkpoint_site,monkeypatch,case):
    s=checkpoint_site;enable(s);mixed_lesson(s)
    old=source_ready(s);before=dict(s.rows[s.fs.SOURCE][old.resource_id])
    if case=='unknown':s.rows['Course Lesson']['L1']['body']='<p>Changed public text</p><a href="/private/files/unknown.pdf">Unknown</a>'
    elif case=='ambiguous':
        row=dict(s.rows['File']['PDF']);row['name']='OTHER';s.rows['File']['OTHER']=row
    else:
        original=s.f.db.get_values
        def broken(doctype,filters,fieldname,**kwargs):
            if doctype=='File' and 'file_url' in filters:raise RuntimeError('synthetic-query-failure')
            return original(doctype,filters,fieldname,**kwargs)
        monkeypatch.setattr(s.f.db,'get_values',broken)
    s.f.db.commit()
    error=RuntimeError if case=='query-error' else s.f.PermissionError
    with pytest.raises(error):s.sync.reconcile_lesson('C','L1')
    assert s.rows[s.fs.SOURCE][old.resource_id]==before
    assert not s.rows[s.sync.outbox.EVENT] and not s.rows[s.sync.outbox.TRANSFER]
