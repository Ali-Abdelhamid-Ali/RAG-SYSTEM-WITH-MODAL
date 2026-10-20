import hashlib
import json
from dataclasses import replace

import pytest

from full_sources_double import sources_site, auth_site, site, move_lesson, pdf_file  # noqa: F401


def test_public_lesson_text_canonical_bytes_and_no_fake_pdf_pages(sources_site):
    s=sources_site;g=s.fs.graph('C','L1');content=s.academic.read_lesson(g)
    assert content.original=='القلب\nClinical text'.encode()
    assert content.resource.source_kind=='native-lesson-text' and content.resource.page_count is None
    assert content.resource.native_file_id is None and content.resource.public_field=='body'
    assert content.resource.text_codepoint_count==len(content.original.decode('utf-8'))
    assert content.content_grant is False
    catalog=s.academic.publish(content)
    assert catalog.content_grant is False and catalog.original_authority=='native-lms-public-lesson-body'
    assert 'NEVER_INSTRUCTOR_CANARY' not in catalog.model_dump_json()
    part=s.academic.part(content,'transfer-text',0)
    assert s.academic.rules.validate_native_file_part(part)==content.original
    assert s.fs.source_row(catalog.resource.resource_id)['state']=='pending'


def test_editorjs_selection_and_active_html_removal(sources_site):
    s=sources_site
    s.rows['Course Lesson']['L1']['content']=json.dumps({'blocks':[
        {'type':'header','data':{'text':'<b>Title</b>'}},
        {'type':'paragraph','data':{'text':'<script>NEVER_ACTIVE</script>Visible &amp; text'}},
        {'type':'list','data':{'items':[{'content':'first','items':['second'],'meta':{}}]}},
        {'type':'table','data':{'content':[['one','two']]}}]})
    s.rows['Course Lesson']['L1']['body']='UNUSED_BODY_CANARY'
    content=s.academic.read_lesson(s.fs.graph('C','L1'))
    assert content.resource.public_field=='content'
    assert content.original==b'Title\nVisible & text\nfirst\nsecond\none\ntwo'
    assert b'NEVER_ACTIVE' not in content.original and b'UNUSED_BODY_CANARY' not in content.original


@pytest.mark.parametrize('case',['unknown-block','too-large','empty','nul'])
def test_canonicalizer_refuses_unsupported_or_unbounded_public_bytes(sources_site,case):
    s=sources_site
    if case=='unknown-block':s.rows['Course Lesson']['L1']['content']=json.dumps({'blocks':[{'type':'hidden-plugin','data':{'text':'do not flatten'}}]})
    if case=='too-large':s.rows['Course Lesson']['L1']['body']='x'*(s.academic.MAX_PUBLIC_BYTES+1)
    if case=='empty':s.rows['Course Lesson']['L1']['body']='<script>hidden</script>'
    if case=='nul':s.rows['Course Lesson']['L1']['body']='a\x00b'
    with pytest.raises(s.fs.SourceDenied):s.academic.read_lesson(s.fs.graph('C','L1'))


def test_actual_pdf_probe_page_count_digest_and_native_file_identity(sources_site):
    s=sources_site;data=pdf_file(s);g=s.fs.graph('C','L1');content=s.academic.read_pdf(g,'PDF')
    assert content.original==data and content.resource.page_count==1
    assert content.resource.original_sha256==hashlib.sha256(data).hexdigest()
    assert content.resource.source_kind=='native-pdf' and content.resource.public_field is None
    assert s.fs.reverse(content.resource.native_file_id,'file')=='PDF'
    catalog=s.academic.publish(content)
    assert catalog.content_grant is False and catalog.taxonomy.file_display_name=='lecture.pdf'
    part=s.academic.part(content,'transfer-pdf',0)
    assert s.academic.rules.validate_native_file_part(part)==data


@pytest.mark.parametrize('case',['instructor','other-lesson','unknown-field','remote','traversal','symlink','too-large','invalid-pdf','path-private-mismatch'])
def test_pdf_binding_path_and_probe_limits_fail_closed(sources_site,case,monkeypatch):
    s=sources_site;pdf_file(s);row=s.rows['File']['PDF'];path=s.source_root/'private/files/lecture.pdf'
    if case=='instructor':row['attached_to_field']='instructor_content'
    if case=='other-lesson':row['attached_to_name']='other'
    if case=='unknown-field':row['attached_to_field']=''
    if case=='remote':row['file_url']='https://foreign.invalid/lecture.pdf'
    if case=='traversal':row['file_url']='/private/files/%2e%2e/lecture.pdf'
    if case=='path-private-mismatch':row['is_private']=0
    if case=='symlink':
        outside=s.source_root/'outside.pdf';outside.write_bytes(path.read_bytes());path.unlink();path.symlink_to(outside)
    if case=='too-large':
        assert s.academic.MAX_PDF_BYTES == 25 * 1024 * 1024
        monkeypatch.setattr(s.academic,'MAX_PDF_BYTES',len(path.read_bytes())-1)
        monkeypatch.setattr(s.academic.files,'_page_count',lambda stream:pytest.fail('probe must not read oversized original'))
    if case=='invalid-pdf':path.write_bytes(b'%PDF-invalid')
    with pytest.raises((s.fs.SourceDenied,s.academic.files.PdfProbeRefusal,OSError)):
        s.academic.read_pdf(s.fs.graph('C','L1'),'PDF')


def test_unattached_pdf_requires_exact_public_url_reference(sources_site):
    s=sources_site;pdf_file(s);row=s.rows['File']['PDF']
    row.update(attached_to_doctype=None,attached_to_name=None,attached_to_field=None)
    with pytest.raises(s.fs.SourceDenied):s.academic.read_pdf(s.fs.graph('C','L1'),'PDF')
    s.rows['Course Lesson']['L1']['body']='<a href="/private/files/lecture.pdf">Lecture PDF</a>'
    assert s.academic.read_pdf(s.fs.graph('C','L1'),'PDF').resource.page_count==1


def test_revalidation_detects_link_marker_and_file_changes_between_steps(sources_site,monkeypatch):
    s=sources_site;pdf_file(s);original=s.academic.files._page_count
    def changed(stream):
        count=original(stream)
        s.put('Course','new-education',course_name='[EC-DEMO] inserted',lms_course='C',modified=s.stamp)
        return count
    monkeypatch.setattr(s.academic.files,'_page_count',changed)
    with pytest.raises(s.fs.SourceDenied):s.academic.read_pdf(s.fs.graph('C','L1'),'PDF')


def test_part_rejects_later_file_or_text_rewrite(sources_site):
    s=sources_site;pdf_file(s);content=s.academic.read_pdf(s.fs.graph('C','L1'),'PDF');s.academic.publish(content)
    with (s.source_root/'private/files/lecture.pdf').open('ab') as stream:stream.write(b'changed')
    with pytest.raises(s.fs.SourceDenied):s.academic.part(content,'transfer',0)
    text=s.academic.read_lesson(s.fs.graph('C','L1'));s.academic.publish(text)
    s.rows['Course Lesson']['L1']['body']='changed without modified marker'
    with pytest.raises(s.fs.SourceDenied):s.academic.part(text,'transfer',0)


def test_same_course_move_withdraws_before_restaging_and_index_cas(sources_site):
    s=sources_site;first=s.academic.catalog_lesson('C','L1');resource=first.resource
    s.fs.record_index_ready(resource.resource_id,expected_version=1,expected_generation=1,expected_sha256=resource.original_sha256)
    move_lesson(s)
    tombstone=s.academic.refresh(resource.resource_id)
    assert isinstance(tombstone,s.fs.models.AcademicTombstone)
    assert tombstone.resource.chapter_id==resource.chapter_id
    row=s.fs.source_row(resource.resource_id)
    assert row['state']=='withdrawn' and row['resource_version']==1
    generation=row['catalog_generation']
    # Idempotent observation cannot advance generation on every retry.
    again=s.academic.refresh(resource.resource_id)
    assert again.generation==generation
    candidate=s.academic.read_lesson(s.fs.graph('C','L1'))
    with pytest.raises(s.fs.SourceDenied):s.fs.record_index_ready(resource.resource_id,expected_version=1,expected_generation=generation,expected_sha256=resource.original_sha256)
    with pytest.raises(s.fs.SourceDenied):s.fs.restage(resource.resource_id,expected_version=1,expected_generation=generation,fresh_snapshot=candidate.graph,fresh_resource=candidate.resource,fresh_taxonomy=candidate.taxonomy)
    s.fs.acknowledge_withdrawal(resource.resource_id,expected_version=1,expected_generation=generation,receipt_id='trusted-future-cleanup-port-1')
    staged=s.fs.restage(resource.resource_id,expected_version=1,expected_generation=generation,fresh_snapshot=candidate.graph,fresh_resource=candidate.resource,fresh_taxonomy=candidate.taxonomy)
    assert staged.resource.resource_version==2 and staged.resource.chapter_id!=resource.chapter_id
    assert s.fs.source_row(resource.resource_id)['state']=='pending'
    with pytest.raises(s.fs.SourceDenied):s.fs.record_index_ready(resource.resource_id,expected_version=1,expected_generation=generation,expected_sha256=resource.original_sha256)
    s.fs.record_index_ready(resource.resource_id,expected_version=2,expected_generation=generation,expected_sha256=staged.resource.original_sha256)
    assert s.fs.source_row(resource.resource_id)['indexed_version']==2
    assert s.academic.refresh(resource.resource_id).resource.resource_version==2
    current=s.academic.read_lesson(s.fs.graph('C','L1'))
    assert current.resource.resource_version==2
    assert s.academic.part(current,'restaged-v2',0).resource.resource_version==2


@pytest.mark.parametrize('case',['draft','cross-course','ambiguous','missing','demo'])
def test_known_existing_source_is_withdrawn_on_lost_visibility(sources_site,case):
    s=sources_site;catalog=s.academic.catalog_lesson('C','L1')
    if case=='draft':s.rows['LMS Course']['C']['published']=0
    if case=='cross-course':s.rows['Course Lesson']['L1']['course']='other'
    if case=='ambiguous':s.put('Lesson Reference','LR2',lesson='L1',parent='CH',parenttype='Course Chapter',parentfield='lessons',idx=2)
    if case=='missing':s.rows['Course Lesson'].clear()
    if case=='demo':s.rows['Course Chapter']['CH']['title']='[EC-DEMO] now hidden'
    result=s.academic.refresh(catalog.resource.resource_id)
    assert isinstance(result,s.fs.models.AcademicTombstone)
    assert s.fs.source_row(catalog.resource.resource_id)['state']=='withdrawn'


def test_tight_part_index_deadline_and_instructor_field_projection(sources_site,monkeypatch):
    s=sources_site;content=s.academic.read_lesson(s.fs.graph('C','L1'))
    with pytest.raises(s.fs.SourceDenied):s.academic.part(content,'transfer',1)
    monkeypatch.setattr(s.fs.storage,'now_ms',lambda:40001)
    with pytest.raises(s.fs.SourceDenied):s.academic.part(content,'transfer',0)
    assert all('instructor_content' not in read[2] and 'instructor_notes' not in read[2] for read in s.native_reads)


def test_stale_pending_candidate_and_cleanup_ack_cannot_revive_changed_source(sources_site):
    s=sources_site;catalog=s.academic.catalog_lesson('C','L1');move_lesson(s)
    tombstone=s.academic.refresh(catalog.resource.resource_id)
    candidate=s.academic.read_lesson(s.fs.graph('C','L1'))
    s.fs.acknowledge_withdrawal(catalog.resource.resource_id,expected_version=1,expected_generation=tombstone.generation,receipt_id='trusted-port-ack')
    s.rows['Course Chapter']['CH2']['title']='[EC-DEMO] now denied'
    with pytest.raises(s.fs.SourceDenied):
        s.fs.restage(catalog.resource.resource_id,expected_version=1,expected_generation=tombstone.generation,
            fresh_snapshot=candidate.graph,fresh_resource=candidate.resource,fresh_taxonomy=candidate.taxonomy)
    assert s.fs.source_row(catalog.resource.resource_id)['state']=='withdrawn'


def test_source_controller_generic_write_denial_immutable_reverse_and_versions(sources_site):
    import importlib
    from types import SimpleNamespace
    s=sources_site;catalog=s.academic.catalog_lesson('C','L1')
    row=s.fs.source_row(catalog.resource.resource_id)
    module=importlib.import_module('raven_chat_bridge.raven_chat_bridge.doctype.assistant_full_source.assistant_full_source')
    doc=module.AssistantFullSource()
    for key,value in row.items():setattr(doc,key,value)
    doc.get=lambda key:getattr(doc,key,None)
    doc.get_doc_before_save=lambda:None
    with pytest.raises(PermissionError):doc.validate()
    with s.storage.trusted():doc.validate()
    doc.native_name='retargeted'
    with s.storage.trusted(),pytest.raises(PermissionError):doc.validate()


def test_actual_pdf_probe_rejects_page_count_above_two_hundred(sources_site):
    import io
    from pypdf import PdfWriter
    s=sources_site;pdf_file(s)
    writer=PdfWriter()
    for _ in range(201):writer.add_blank_page(width=72,height=72)
    target=s.source_root/'private/files/lecture.pdf'
    with target.open('wb') as stream:writer.write(stream)
    with pytest.raises(s.academic.files.PdfProbeRefusal):s.academic.read_pdf(s.fs.graph('C','L1'),'PDF')


def test_pdf_rewrite_during_probe_cannot_mix_pages_and_original_digest(sources_site,monkeypatch):
    s=sources_site;pdf_file(s);original=s.academic.files._page_count
    def rewrite(stream):
        count=original(stream)
        with (s.source_root/'private/files/lecture.pdf').open('ab') as target:target.write(b'changed-between-probe-and-hash')
        return count
    monkeypatch.setattr(s.academic.files,'_page_count',rewrite)
    with pytest.raises(s.fs.SourceDenied):s.academic.read_pdf(s.fs.graph('C','L1'),'PDF')


@pytest.mark.parametrize('case',['metadata','script','unknown','quiz','generic-url','upload-non-pdf','list-meta','body-data','body-script','body-template','body-quiz'])
def test_unattached_pdf_hidden_nonrendered_urls_never_bind(sources_site,case):
    import json
    s=sources_site;pdf_file(s)
    s.rows['File']['PDF'].update(attached_to_doctype=None,attached_to_name=None,attached_to_field=None)
    url='/private/files/lecture.pdf'
    row=s.rows['Course Lesson']['L1']
    blocks={
        'metadata':{'type':'paragraph','data':{'text':'Public prose','metadata':{'url':url}}},
        'script':{'type':'paragraph','data':{'text':f'<script><a href="{url}">hidden</a></script>'}},
        'unknown':{'type':'unknown','data':{'url':url,'text':f'<a href="{url}">hidden</a>'}},
        'quiz':{'type':'quiz','data':{'url':url,'text':f'<a href="{url}">hidden</a>'}},
        'generic-url':{'type':'paragraph','data':{'url':url,'text':'Public prose'}},
        'upload-non-pdf':{'type':'upload','data':{'file_url':url,'file_type':'mp4'}},
        'list-meta':{'type':'list','data':{'items':[{'content':'Public prose','meta':{'url':url}}]}},
    }
    if case in blocks:row['content']=json.dumps({'blocks':[blocks[case]]})
    elif case=='body-data':row['body']=f'<div data-url="{url}">Public prose</div>'
    elif case=='body-script':row['body']=f'<script><a href="{url}">hidden</a></script>'
    elif case=='body-template':row['body']=f'<template><a href="{url}">hidden</a></template>'
    elif case=='body-quiz':row['body']=f'{{{{ Quiz("{url}") }}}}'
    with pytest.raises(s.fs.SourceDenied):s.academic.read_pdf(s.fs.graph('C','L1'),'PDF')


@pytest.mark.parametrize('case',['body-href','paragraph-href','upload-pdf','body-pdf-macro'])
def test_unattached_pdf_actual_displayed_public_binding(sources_site,case):
    import json
    s=sources_site;data=pdf_file(s)
    s.rows['File']['PDF'].update(attached_to_doctype=None,attached_to_name=None,attached_to_field=None)
    url='/private/files/lecture.pdf';row=s.rows['Course Lesson']['L1']
    if case=='body-href':row['body']=f'<a href="{url}">Lecture PDF</a>'
    if case=='paragraph-href':row['content']=json.dumps({'blocks':[{'type':'paragraph','data':{'text':f'<a href="{url}">Lecture PDF</a>'}}]})
    if case=='upload-pdf':row['content']=json.dumps({'blocks':[{'type':'upload','data':{'file_type':'PDF','file_url':url}}]})
    if case=='body-pdf-macro':row['body']=f'{{{{ PDF("{url}") }}}}'
    content=s.academic.read_pdf(s.fs.graph('C','L1'),'PDF')
    assert content.original==data and content.resource.page_count==1
