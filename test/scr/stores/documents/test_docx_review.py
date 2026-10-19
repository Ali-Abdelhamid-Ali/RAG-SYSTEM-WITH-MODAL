"""Adversarial DOCX review gate; no application/model/network dependencies."""
from zipfile import ZipFile

import pytest

from scr.stores.documents.extraction import DocumentExtractionRejected, load_docx_documents

NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'


def _archive(tmp_path, body, *, parts=None):
    path = tmp_path / 'review.docx'
    with ZipFile(path, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', f'<w:document xmlns:w="{NS}"><w:body>{body}</w:body></w:document>')
        for name, value in (parts or {}).items():
            archive.writestr(name, value)
    return str(path)


def _numbers():
    return f'''<w:numbering xmlns:w="{NS}"><w:abstractNum w:abstractNumId="1">
    <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>
    <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2."/></w:lvl>
    </w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="1"/></w:num></w:numbering>'''


def test_direct_number_id_preserves_inherited_nested_level_or_rejects(tmp_path):
    styles = f'''<w:styles xmlns:w="{NS}"><w:style w:styleId="Nested" w:type="paragraph"><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr></w:pPr></w:style></w:styles>'''
    body = '''<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>Assessment</w:t></w:r></w:p>
    <w:p><w:pPr><w:pStyle w:val="Nested"/><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>Do not administer</w:t></w:r></w:p>'''
    path = _archive(tmp_path, body, parts={'word/numbering.xml':_numbers(), 'word/styles.xml':styles})
    try:
        extracted = load_docx_documents(path)[0].page_content
    except DocumentExtractionRejected:
        return  # An explicitly unsupported hierarchy is safer than wrong numbering.
    assert extracted == '1. Assessment\n1.1. Do not administer'


def test_unreferenced_header_is_not_treated_as_source_evidence(tmp_path):
    path = _archive(tmp_path, '<w:p><w:r><w:t>Actual body</w:t></w:r></w:p>', parts={
        'word/header99.xml':f'<w:hdr xmlns:w="{NS}"><w:p><w:r><w:t>Unused conflicting dose</w:t></w:r></w:p></w:hdr>'})
    try:
        extracted = load_docx_documents(path)[0].page_content
    except DocumentExtractionRejected:
        return
    assert extracted == 'Actual body'


@pytest.mark.parametrize('field', [
    '<w:fldSimple w:instr="REF CriticalInstruction"/>',
    '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>REF CriticalInstruction</w:instrText></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r>',
])
def test_missing_field_result_is_not_silent_success(tmp_path, field):
    path = _archive(tmp_path, '<w:p><w:r><w:t>Follow instruction: </w:t></w:r>'+field+'</w:p>')
    with pytest.raises(DocumentExtractionRejected):
        load_docx_documents(path)


def test_alternate_content_cannot_concatenate_choice_and_fallback(tmp_path):
    body = '''<w:p><mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" xmlns:x="urn:unknown"><mc:Choice Requires="x"><w:r><w:t>Administer</w:t></w:r></mc:Choice><mc:Fallback><w:r><w:t>Do not administer</w:t></w:r></mc:Fallback></mc:AlternateContent></w:p>'''
    path = _archive(tmp_path, body)
    with pytest.raises(DocumentExtractionRejected):
        load_docx_documents(path)


def test_number_id_zero_removes_inherited_numbering(tmp_path):
    styles = f'<w:styles xmlns:w="{NS}"><w:style w:styleId="List" w:type="paragraph"><w:pPr><w:numPr><w:numId w:val="1"/></w:numPr></w:pPr></w:style></w:styles>'
    path = _archive(tmp_path, '<w:p><w:pPr><w:pStyle w:val="List"/><w:numPr><w:numId w:val="0"/></w:numPr></w:pPr><w:r><w:t>No list</w:t></w:r></w:p>', parts={'word/styles.xml':styles, 'word/numbering.xml':_numbers()})
    assert load_docx_documents(path)[0].page_content == 'No list'


def test_external_entity_is_rejected_without_expanding_local_file(tmp_path):
    source = tmp_path/'private.txt'; source.write_text('must not be imported')
    path = tmp_path/'entity.docx'
    with ZipFile(path, 'w') as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', f'<!DOCTYPE document [<!ENTITY secret SYSTEM "{source.as_uri()}">]><w:document xmlns:w="{NS}"><w:body><w:p><w:r><w:t>&secret;</w:t></w:r></w:p></w:body></w:document>')
    with pytest.raises(DocumentExtractionRejected):
        load_docx_documents(str(path))


@pytest.mark.parametrize("inherit", [False, True])
def test_referenced_section_headers_preserve_order_and_ignore_unused_parts(tmp_path, inherit):
    relation_ns = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    def paragraph(value):
        return f'<w:p><w:r><w:t>{value}</w:t></w:r></w:p>'
    header1 = f'<w:hdr xmlns:w="{NS}">{paragraph("Header A")}</w:hdr>'
    header2 = f'<w:hdr xmlns:w="{NS}">{paragraph("Header B")}</w:hdr>'
    body = f'''<w:p><w:pPr><w:sectPr><w:headerReference xmlns:r="{relation_ns}" r:id="h1" w:type="default"/></w:sectPr></w:pPr><w:r><w:t>Body A</w:t></w:r></w:p>{paragraph("Body B")}<w:sectPr><w:headerReference xmlns:r="{relation_ns}" r:id="h2" w:type="default"/></w:sectPr>'''
    parts = {'word/header1.xml':header1,'word/header2.xml':header2, 'word/header99.xml':header1.replace('Header A', 'UNUSED'),
             'word/_rels/document.xml.rels':f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="h1" Type="{relation_ns}/header" Target="header1.xml"/><Relationship Id="h2" Type="{relation_ns}/header" Target="header2.xml"/></Relationships>'}
    if inherit:
        body = body.replace(f'<w:headerReference xmlns:r="{relation_ns}" r:id="h2" w:type="default"/>', '')
    result = load_docx_documents(_archive(tmp_path, body, parts=parts))[0]
    assert result.page_content == ('Header A\nBody A\nBody B' if inherit else 'Header A\nBody A\nHeader B\nBody B')
    assert 'page' not in result.metadata


def test_nested_list_without_parent_is_rejected_instead_of_inventing_parent(tmp_path):
    body = '<w:p><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>Only child</w:t></w:r></w:p>'
    with pytest.raises(DocumentExtractionRejected):
        load_docx_documents(_archive(tmp_path, body, parts={'word/numbering.xml':_numbers()}))


def test_style_level_association_wins_over_style_ilvl(tmp_path):
    styles = f'<w:styles xmlns:w="{NS}"><w:style w:styleId="Nested" w:type="paragraph"><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr></w:style></w:styles>'
    numbers = _numbers().replace('<w:lvl w:ilvl="1">', '<w:lvl w:ilvl="1"><w:pStyle w:val="Nested"/>')
    body = '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>Parent</w:t></w:r></w:p><w:p><w:pPr><w:pStyle w:val="Nested"/></w:pPr><w:r><w:t>Child</w:t></w:r></w:p>'
    assert load_docx_documents(_archive(tmp_path, body, parts={'word/styles.xml':styles,'word/numbering.xml':numbers}))[0].page_content == '1. Parent\n1.1. Child'


@pytest.mark.parametrize('target', ['https://example.invalid/header.xml', '../../header.xml'])
def test_header_external_or_outside_package_target_is_rejected(tmp_path, target):
    relation_ns = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
    body = f'<w:p><w:r><w:t>Body</w:t></w:r></w:p><w:sectPr><w:headerReference xmlns:r="{relation_ns}" r:id="h1" w:type="default"/></w:sectPr>'
    parts = {'word/_rels/document.xml.rels':f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="h1" Type="{relation_ns}/header" Target="{target}"/></Relationships>'}
    with pytest.raises(DocumentExtractionRejected):
        load_docx_documents(_archive(tmp_path, body, parts=parts))


def test_unpaginated_docx_stays_unpaginated_through_retention_and_vector_payload(tmp_path):
    import json
    from hashlib import sha256
    from types import SimpleNamespace
    from uuid import uuid4

    from scr.stores.library.contracts import ClaimedIndexContext
    from scr.stores.library.core import LibraryConflict
    from scr.stores.library.pipeline import _manifest_chunk, _numbered_chunks, build_hybrid_vector_points, extract_retained_snapshot
    docs = load_docx_documents(_archive(tmp_path, '<w:p><w:r><w:t>Unpaginated clinical note</w:t></w:r></w:p>'))
    chunks = _numbered_chunks(docs)
    text = docs[0].page_content
    manifest = json.dumps({'format':'library-extraction-v2', 'chunks':[_manifest_chunk(chunk) for chunk in chunks]})
    context = ClaimedIndexContext(job_id=uuid4(), lease_fence=1, resource_id=uuid4(), version_id=uuid4(), scope='private', owner_user_id='student@example.invalid', course_ref='course/a', chapter_ref=None, version_number=1, original_relative_path='private/a/b/source.docx', original_digest=sha256(text.encode()).hexdigest(), source_name='source.docx', source_media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document', source_kind='file', source_url=None, extracted_text=text, text_digest=sha256(text.encode()).hexdigest(), extraction_manifest=manifest, index_profile='hybrid-v1')
    draft, retained = extract_retained_snapshot(context)
    with pytest.raises(LibraryConflict, match="legacy_payload_retired"):
        build_hybrid_vector_points(context=context, chunks=retained, embeddings=[SimpleNamespace(dense=(.1,)*1024, sparse_indices=(1,), sparse_values=(.2,))], extraction_manifest=draft.extraction_manifest)
    assert retained[0].page is None and retained[0].pages == ()
