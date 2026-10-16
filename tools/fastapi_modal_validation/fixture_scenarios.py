"""Bounded synthetic content/state only; never publishes application DB rows.

State is private fixture SQLite, distinct from SQL library/index persistence.
Every phase transition requires the isolated signed control route plus revision CAS.
"""
from __future__ import annotations
import hashlib
import json
import sqlite3

PHASES = ('baseline', 'multichunk', 'new_ids', 'changed', 'deleted', 'unpublished', 'revoked')
NEW_LESSON = 'synthetic-added-lesson-20261016'
NEW_FILE = 'synthetic-added-file-20261016'
BASE_FILE = 'synthetic-pdf-file-20261016'
MULTICHUNK_FILE = 'synthetic-multichunk-file-20261016'
CONTROL_PATH = '/validation/synthetic-state'
CONTROL_OWNER = 'synthetic-fixture-controller@service.invalid'
PROJECT = 'rag-fastapi-modal-20261016'


def synthetic_pdf(revision=0, *, private=False):
    """Three-page ASCII PDF with nonmedical, explicitly synthetic topic paragraphs."""
    if type(private) is not bool or type(revision) is not int or revision not in (0, 1):
        raise ValueError('invalid_synthetic_revision')
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R 5 0 R 7 0 R] /Count 3 >>']
    topics = ('PRIVATE AMBER','PRIVATE SILVER','PRIVATE INDIGO') if private else ('ORBITAL GARDEN','COPPER LIBRARY','VIOLET HARBOR')
    symbol = 'Z' if private else ('M' if revision == 1 else 'K')
    for page, topic in enumerate(topics, 1):
        lines = [f'SYNTHETIC ONLY - {topic} - PAGE {page} - REVISION {revision}']
        for n in range(32):
            lines.append(f'{topic} section {n:02d}: fictional archive unit {page * 100 + n}.')
            lines.append(f'The imaginary {topic.lower()} ledger uses symbol {symbol}{page}{n:02d}.')
        stream = ('BT /F1 8 Tf 10 TL 24 770 Td\n' + '\n'.join(
            ('T* ' if i else '') + '(' + line + ') Tj' for i, line in enumerate(lines)) + '\nET').encode('ascii')
        content_id = 4 + (page - 1) * 2
        objects.append(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 9 0 R >> >> /Contents {content_id} 0 R >>'.encode())
        objects.append(b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream')
    objects.append(b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>')
    raw = bytearray(b'%PDF-1.4\n'); offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(raw)); raw.extend(f'{i} 0 obj\n'.encode() + obj + b'\nendobj\n')
    xref = len(raw);raw.extend(f'xref\n0 {len(objects)+1}\n0000000000 65535 f \n'.encode())
    for offset in offsets[1:]:raw.extend(f'{offset:010d} 00000 n \n'.encode())
    raw.extend(f'trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode())
    assert len(raw) <= 262144
    return bytes(raw)


class ScenarioState:
    def __init__(self, path):
        self.path = path
        with self.db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS synthetic_state (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, phase TEXT NOT NULL)')
            c.execute("INSERT OR IGNORE INTO synthetic_state VALUES(1,0,'baseline')")
    def db(self):return sqlite3.connect(self.path, timeout=5)
    def read(self):
        with self.db() as c: revision, phase = c.execute('SELECT revision,phase FROM synthetic_state WHERE id=1').fetchone()
        if type(revision) is not int or not 0 <= revision < len(PHASES) or phase not in PHASES or PHASES[revision] != phase:
            raise ValueError('synthetic_state_corrupt')
        return {'synthetic':True,'revision':revision,'phase':phase}
    def advance(self, expected_revision, phase):
        if type(expected_revision) is not int or phase not in PHASES:
            raise ValueError('invalid_synthetic_transition')
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            current = c.execute('SELECT revision,phase FROM synthetic_state WHERE id=1').fetchone()
            if current != (expected_revision, PHASES[expected_revision] if 0 <= expected_revision < len(PHASES) else None):
                raise ValueError('synthetic_revision_conflict')
            if expected_revision + 1 >= len(PHASES) or PHASES[expected_revision + 1] != phase:
                raise ValueError('synthetic_transition_not_next')
            if c.execute('UPDATE synthetic_state SET revision=?,phase=? WHERE id=1 AND revision=?',
                         (expected_revision+1,phase,expected_revision)).rowcount != 1:
                raise ValueError('synthetic_revision_conflict')
        return self.read()


def view(fixture, original_pdf, state, baseline_catalog, baseline_lesson):
    """Materialize native read contracts. Baseline remains byte-for-byte semantically unchanged."""
    phase = state['phase']; revision = PHASES.index(phase)
    catalog = baseline_catalog(fixture)
    base = baseline_lesson(fixture, len(original_pdf))
    files = {BASE_FILE:original_pdf};lessons = {fixture['lesson']:base}
    if revision:
        raw = synthetic_pdf(0);files[MULTICHUNK_FILE] = raw
        base['attachments'].append(dict(base['attachments'][0], file=MULTICHUNK_FILE,size=len(raw),digest=hashlib.sha256(raw).hexdigest(),file_name='synthetic-three-topics.pdf',modified='2026-10-16T00:01:00Z'))
        base['modified']='2026-10-16T00:01:00Z'
        if revision >= 2:
            raw = synthetic_pdf(1 if revision >= 3 else 0);files[NEW_FILE] = raw
            added = dict(base, lesson=NEW_LESSON, modified='2026-10-16T00:03:00Z' if revision >= 3 else '2026-10-16T00:02:00Z')
            added['attachments']=[dict(base['attachments'][0],file=NEW_FILE,file_name='synthetic-added-topics.pdf',size=len(raw),digest=hashlib.sha256(raw).hexdigest(),modified=added['modified'])]
            lessons[NEW_LESSON]=added
            item=dict(catalog['items'][-1],name=NEW_LESSON,title='SYNTHETIC added lesson',modified='2026-10-16T00:02:00Z')
            item.pop('digest');item['digest']=hashlib.sha256(json.dumps(item,sort_keys=True).encode()).hexdigest();catalog['items'].append(item)
        if revision >= 4:
            lessons[NEW_LESSON]['attachments']=[];files.pop(NEW_FILE)
            lessons[NEW_LESSON]['modified']='2026-10-16T00:04:00Z'
        if revision >= 5:
            catalog['items']=[item for item in catalog['items'] if item['name'] != NEW_LESSON]
            lessons.pop(NEW_LESSON)
    return catalog,lessons,files
