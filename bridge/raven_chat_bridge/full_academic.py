"""CPU-only native academic observations/producers. No RPC, transport or GPU.

The C1 Catalog has content_grant=False. A content snapshot is not a student
read certificate; C4b must supply primary/range and business-read authority.
"""
import base64
import hashlib
import json
import os
import re
import stat
import time
from dataclasses import dataclass, field
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

import frappe

from . import files, full_sources as sources, storage
from . import v21_models as models, v21_rules as rules

MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_PUBLIC_BYTES = 512 * 1024
PART_BYTES = 512 * 1024
CANONICALIZER_DIGEST = hashlib.sha256(b'full-native-public-text-v1;htmlparser-no-active-tags;editorjs-public-blocks;lf;unicode-verbatim;codepoint-offsets').hexdigest()
PUBLIC_FIELDS = ['name', 'content', 'body', 'modified']
FILE_FIELDS = ['name', 'file_name', 'file_url', 'is_folder', 'is_private', 'modified',
               'attached_to_doctype', 'attached_to_name', 'attached_to_field']


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.suppressed = []

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'noscript', 'iframe', 'object'}:
            self.suppressed.append(tag)
        if not self.suppressed and tag in {'p', 'div', 'li', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'tr'}:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if self.suppressed and self.suppressed[-1] == tag:
            self.suppressed.pop()
        elif not self.suppressed and tag in {'p', 'div', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'tr'}:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.suppressed:
            self.parts.append(data)


def _plain(value):
    sources.need(type(value) is str and len(value.encode('utf-8')) <= MAX_PUBLIC_BYTES)
    parser = _Text()
    parser.feed(value)
    parser.close()
    result = '\n'.join(line.strip() for line in re.sub('[\t\r\f\v ]+', ' ', ''.join(parser.parts)).split('\n'))
    return '\n'.join(line for line in result.split('\n') if line)


def public_field(row):
    """Mirror the displayed public field; never inspect instructor columns."""
    content = row['content'] or ''
    body = row['body'] or ''
    sources.need(type(content) is str and type(body) is str)
    sources.need(len(content.encode('utf-8')) <= MAX_PUBLIC_BYTES and len(body.encode('utf-8')) <= MAX_PUBLIC_BYTES)
    parsed = None
    if content.strip():
        try:
            parsed = json.loads(content)
        except (ValueError, RecursionError):
            raise sources.SourceDenied() from None
    if isinstance(parsed, dict) and isinstance(parsed.get('blocks'), list) and parsed['blocks']:
        sources.need(len(parsed['blocks']) <= 1000)
        return 'content', content, parsed['blocks']
    return 'body', body, None


def canonical_public(row):
    selected, raw, blocks = public_field(row)
    if blocks is None:
        text = _plain(raw)
    else:
        pieces = []
        remaining = 5000
        def item(value, depth=0):
            nonlocal remaining
            remaining -= 1
            sources.need(remaining >= 0 and depth <= 8)
            if isinstance(value, str):
                pieces.append(_plain(value))
            elif isinstance(value, list):
                for child in value:
                    item(child, depth + 1)
            elif isinstance(value, dict):
                sources.need(set(value) <= {'content', 'items', 'meta'})
                if 'content' in value:
                    item(value['content'], depth + 1)
                if 'items' in value:
                    item(value['items'], depth + 1)
            else:
                raise sources.SourceDenied()
        for block in blocks:
            sources.need(isinstance(block, dict) and type(block.get('type')) is str and isinstance(block.get('data'), dict))
            data, kind = block['data'], block['type']
            if kind in {'paragraph', 'header', 'quote'}:
                item(data.get('text', ''))
                if kind == 'quote':item(data.get('caption', ''))
            elif kind in {'list', 'checklist'}:
                # Checklist item objects have only text/checked; no hidden data is flattened.
                values = data.get('items', [])
                if kind == 'checklist':
                    sources.need(isinstance(values, list) and all(isinstance(v, dict) and set(v) <= {'text','checked'} for v in values))
                    values = [v.get('text', '') for v in values]
                item(values)
            elif kind == 'table':item(data.get('content', []))
            elif kind == 'code':item(data.get('code', ''))
            elif kind == 'warning':item(data.get('title', ''));item(data.get('message', ''))
            elif kind in {'image', 'upload', 'embed', 'video', 'audio'}:
                item(data.get('caption', ''));item(data.get('title', ''))
            elif kind in {'delimiter', 'quiz'}:
                # Quiz IDs/media are not fabricated lesson prose or separately fetched.
                continue
            else:
                raise sources.SourceDenied()
        text = '\n'.join(piece for piece in pieces if piece)
    data = text.encode('utf-8')
    sources.need(bool(data) and len(data) <= MAX_PUBLIC_BYTES and '\x00' not in text, 'not-authorized')
    return selected, data


def _public_row(snapshot):
    found = frappe.db.get_values('Course Lesson', filters={'name': snapshot.lesson}, fieldname=PUBLIC_FIELDS,
        as_dict=True, for_update=True, cache=False, limit=2, order_by=None)
    sources.need(len(found) == 1 and found[0]['name'] == snapshot.lesson, 'missing')
    row = dict(found[0])
    sources.need(str(row['modified']) == str(snapshot.values()['lesson']['modified']), 'source-changed')
    return row


class _RenderedLinks(HTMLParser):
    """Only href of visible anchor markup, never attributes or active content."""
    BLOCKED = {'script', 'style', 'noscript', 'iframe', 'object', 'template',
               'head', 'textarea', 'code', 'pre', 'form', 'select', 'button'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocked = []
        self.urls = set()

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCKED:
            self.blocked.append(tag)
        if not self.blocked and tag == 'a':
            hrefs = [value for key, value in attrs if key == 'href']
            if len(hrefs) == 1 and type(hrefs[0]) is str:
                self.urls.add(hrefs[0])

    def handle_endtag(self, tag):
        if self.blocked and self.blocked[-1] == tag:
            self.blocked.pop()


def rendered_public_urls(public):
    """Pinned LMS displayed fields only; this is not a general JSON URL search.

    upload.js renders PDF from data.file_url with file_type == 'PDF'.
    LessonContent.vue displays anchors or the PDF macro, not arbitrary metadata.
    """
    selected, raw, blocks = public_field(public)
    urls = set()
    remaining = 5000

    def markup(value):
        sources.need(type(value) is str and len(value.encode('utf-8')) <= MAX_PUBLIC_BYTES)
        parser = _RenderedLinks()
        parser.feed(value)
        parser.close()
        urls.update(parser.urls)

    def items(value, depth=0):
        nonlocal remaining
        remaining -= 1
        sources.need(remaining >= 0 and depth <= 8)
        if type(value) is str:
            markup(value)
        elif isinstance(value, list):
            for child in value:items(child, depth + 1)
        elif isinstance(value, dict):
            # List content/items render; list metadata does not.
            if 'content' in value:items(value['content'], depth + 1)
            if 'items' in value:items(value['items'], depth + 1)

    if selected == 'body':
        for block in raw.split('\n\n'):
            # Match native macro precedence; a Quiz/Video block is not PDF prose.
            if any(marker in block for marker in ('{{ YouTubeVideo', '{{ Quiz', '{{ Video')):
                continue
            if '{{ PDF' in block:
                match = re.fullmatch(r"\s*\{\{ PDF\([\"']([^\"']+)[\"']\)\s*\}\}\s*", block)
                if match:urls.add(match[1])
            elif not any(marker in block for marker in ('{{ Audio', '{{ Embed')):
                markup(block)
    else:
        for block in blocks:
            sources.need(isinstance(block, dict))
            data, kind = block.get('data'), block.get('type')
            if not isinstance(data, dict):continue
            if kind == 'upload' and data.get('file_type') == 'PDF':
                if type(data.get('file_url')) is str:urls.add(data['file_url'])
            elif kind in {'paragraph', 'header', 'quote'}:
                markup(data.get('text', ''))
                if kind == 'quote':markup(data.get('caption', ''))
            elif kind == 'list':items(data.get('items', []))
            elif kind == 'checklist':
                values=data.get('items', [])
                sources.need(isinstance(values, list))
                for item in values:
                    if isinstance(item, dict):markup(item.get('text', ''))
            elif kind == 'table':items(data.get('content', []))
            elif kind == 'warning':
                markup(data.get('title', ''));markup(data.get('message', ''))
            # quiz, unknown, code and generic url/metadata are never file bindings.
    sources.need(len(urls) <= 1000)
    return {unquote(unescape(url)) for url in urls}


def _file(snapshot, name, public):
    sources.native_name(name)
    found = frappe.db.get_values('File', filters={'name': name}, fieldname=FILE_FIELDS,
        as_dict=True, for_update=True, cache=False, limit=2, order_by=None)
    sources.need(len(found) == 1 and found[0]['name'] == name, 'missing')
    row = dict(found[0])
    sources.need(row['is_folder'] in (0, False) and row['is_private'] in (0, 1, False, True))
    sources.need(type(row['file_name']) is str and row['file_name'].lower().endswith('.pdf'))
    sources.need(row['attached_to_field'] not in {'instructor_content', 'instructor_notes'}, 'not-authorized')
    direct = (row['attached_to_doctype'], row['attached_to_name'], row['attached_to_field']) == ('Course Lesson', snapshot.lesson, public_field(public)[0])
    unattached = not row['attached_to_doctype'] and not row['attached_to_name'] and not row['attached_to_field']
    selected, raw, _ = public_field(public)
    urls = rendered_public_urls(public)
    sources.need(direct or (unattached and type(row['file_url']) is str and unquote(row['file_url']) in urls), 'not-authorized')
    sources.need(type(row['file_url']) is str and len(row['file_url']) <= 2048 and not any(ord(c) < 32 for c in row['file_url']))
    parsed = urlsplit(row['file_url'])
    sources.need(not any((parsed.scheme, parsed.netloc, parsed.query, parsed.fragment)))
    path = unquote(parsed.path)
    sources.need(path.startswith('/private/files/') or path.startswith('/files/'))
    prefix = '/private/files/' if path.startswith('/private/files/') else '/files/'
    sources.need(bool(row['is_private']) == prefix.startswith('/private'))
    filename = path[len(prefix):]
    sources.need(filename not in ('', '.', '..') and '/' not in filename and '\\' not in filename
        and '\x00' not in filename and filename.lower().endswith('.pdf'))
    try:
        site = Path(frappe.get_site_path()).resolve(strict=True)
        base = site / ('private' if prefix.startswith('/private') else 'public') / 'files'
        sources.need(base.resolve(strict=True) == base and base.is_dir())
    except FileNotFoundError:
        raise sources.SourceDenied('missing') from None
    except OSError:
        raise sources.SourceDenied('not-authorized') from None
    target = base / filename
    sources.need(target.parent == base)
    return row, target


def _signature(value):
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _metadata(row):
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)


def _resource(snapshot, *, data, source_kind, file_alias=None, public=None, pages=None):
    course, chapter, lesson, placement = sources.graph_aliases(snapshot)
    kind = 'text' if source_kind == 'native-lesson-text' else 'pdf'
    native = snapshot.lesson if kind == 'text' else sources.reverse(file_alias, 'file')
    resource_id = sources.alias(kind, native, lesson)
    existing = sources.source_row(resource_id, optional=True)
    version = existing['resource_version'] if existing else 1
    generation = existing['catalog_generation'] if existing else 1
    return models.AcademicResource(kind='academic', site=sources.config.site(), resource_id=resource_id,
        resource_version=version, course_id=course, chapter_id=chapter, lesson_id=lesson, placement_id=placement,
        source_kind=source_kind, native_file_id=file_alias, public_field=public,
        canonicalizer_digest=CANONICALIZER_DIGEST if kind == 'text' else None,
        text_codepoint_count=len(data.decode('utf-8')) if kind == 'text' else None,
        original_sha256=hashlib.sha256(data).hexdigest(), media_type='text/plain; charset=utf-8' if kind == 'text' else 'application/pdf',
        byte_length=len(data), page_count=pages, catalog_generation=generation)


def _taxonomy(snapshot, filename=None):
    values = snapshot.values()
    return models.Taxonomy(document_title=values['lesson']['title'], file_display_name=filename,
        course_title=values['course']['title'], chapter_title=values['chapter']['title'], lesson_title=values['lesson']['title'])


@dataclass(frozen=True)
class AcademicContentSnapshot:
    graph: sources.NativeGraphSnapshot
    resource: models.AcademicResource
    taxonomy: models.Taxonomy
    original: bytes = field(repr=False)
    native_file: str | None = None
    file_metadata: str | None = None
    file_signature: tuple | None = None
    student: str | None = None
    content_grant: bool = field(default=False, init=False)


def read_lesson(snapshot, *, student=None):
    sources.enabled()
    sources.revalidate(snapshot, student=student)
    row = _public_row(snapshot)
    selected, data = canonical_public(row)
    sources.revalidate(snapshot, student=student)
    sources.need(canonical_public(_public_row(snapshot)) == (selected, data), 'source-changed')
    resource = _resource(snapshot, data=data, source_kind='native-lesson-text', public=selected)
    rules.validate_academic_original(resource, data)
    return AcademicContentSnapshot(snapshot, resource, _taxonomy(snapshot), data, student=student)


def read_pdf(snapshot, file_name, *, student=None):
    sources.enabled()
    started = time.monotonic()
    sources.revalidate(snapshot, student=student)
    public = _public_row(snapshot)
    row, target = _file(snapshot, file_name, public)
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            sources.need(stat.S_ISREG(before.st_mode) and 1 <= before.st_size <= MAX_PDF_BYTES)
            # Existing isolated CPU probe:3s timeout/200pages, no text extraction.
            pages = files._page_count(stream)
            stream.seek(0)
            data = stream.read(MAX_PDF_BYTES + 1)
            after = os.fstat(stream.fileno())
            sources.need(_signature(before) == _signature(after) == _signature(os.stat(target, follow_symlinks=False)), 'source-changed')
    except FileNotFoundError:
        raise sources.SourceDenied('missing') from None
    except OSError:
        raise sources.SourceDenied() from None
    sources.need(len(data) == before.st_size and len(data) <= MAX_PDF_BYTES and data.startswith(b'%PDF-'))
    sources.need(time.monotonic() - started <= 5, 'source-changed')
    sources.revalidate(snapshot, student=student)
    current, current_path = _file(snapshot, file_name, _public_row(snapshot))
    sources.need(_metadata(current) == _metadata(row) and current_path == target, 'source-changed')
    file_alias = sources.register('file', file_name)['alias']
    resource = _resource(snapshot, data=data, source_kind='native-pdf', file_alias=file_alias, pages=pages)
    rules.validate_academic_original(resource, data)
    return AcademicContentSnapshot(snapshot, resource, _taxonomy(snapshot, row['file_name']), data,
        native_file=file_name, file_metadata=_metadata(row), file_signature=_signature(before), student=student)


def _validate_content(content):
    sources.need(0 <= storage.now_ms() - content.graph.observed_at_ms <= 30_000, 'source-changed')
    rules.validate_academic_original(content.resource, content.original)
    sources.revalidate(content.graph, student=content.student)
    if content.native_file:
        current, path = _file(content.graph, content.native_file, _public_row(content.graph))
        sources.need(_metadata(current) == content.file_metadata and _signature(os.stat(path, follow_symlinks=False)) == content.file_signature, 'source-changed')
        sources.need(content.resource.native_file_id == sources.alias('file', content.native_file))
    else:
        _, current = canonical_public(_public_row(content.graph))
        sources.need(current == content.original, 'source-changed')


def publish(content):
    """Internal service catalog observation; content_grant is always False."""
    sources.need(content.student is None, 'not-authorized')
    _validate_content(content)
    return sources.observe(content.graph, content.resource, content.taxonomy)


def catalog_lesson(course, lesson):
    return publish(read_lesson(sources.graph(course, lesson)))


def catalog_pdf(course, lesson, file_name):
    return publish(read_pdf(sources.graph(course, lesson), file_name))


def refresh(value):
    row = sources.source_row(value)
    sources.need(row['kind'] in {'text', 'pdf'} and bool(row['resource_json']))
    try:
        graph = sources.graph(row['native_course'], row['native_lesson'])
        content = read_lesson(graph) if row['kind'] == 'text' else read_pdf(graph, row['native_name'])
        return publish(content)
    except sources.SourceDenied as error:
        return sources.withdraw(value, reason=error.code)
    except files.PdfProbeRefusal as error:
        if error.code == 'pdf_timeout':
            raise
        return sources.withdraw(value, reason='ambiguous')


def part(content, transfer_id, index):
    """Bounded native original part, not a student grant or an HTTP endpoint."""
    sources.enabled()
    sources.need(type(index) is int and 0 <= index < (len(content.original) + PART_BYTES - 1) // PART_BYTES)
    _validate_content(content)
    row = sources.source_row(content.resource.resource_id)
    sources.need(row['state'] in {'pending','ready'} and models.AcademicResource.model_validate_json(row['resource_json']) == content.resource, 'source-changed')
    data = content.original[index * PART_BYTES:(index + 1) * PART_BYTES]
    value = models.AcademicFilePart(contract='assistant-v2.1', profile='full-r1', domain='academic.file-part',
        site=content.resource.site, resource=content.resource, transfer_id=transfer_id, part_index=index,
        part_count=(len(content.original) + PART_BYTES - 1) // PART_BYTES, offset=index * PART_BYTES,
        byte_length=len(data), part_sha256=hashlib.sha256(data).hexdigest(), data_b64=base64.b64encode(data).decode())
    rules.validate_native_file_part(value)
    sources.revalidate(content.graph, student=content.student)
    return value
