"""Scan every current-project root and classify only exact snapshot bindings."""
from uuid import UUID
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_trace_pages import project_roots

_FIELDS = ['id', 'session_id', 'parent_run_id', 'trace_id', 'name', 'extra']


def _value(row, name):
    return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


def scan_trace_roots(client, *, project_id, snapshot, owner, site, redactor, project_fingerprint=None, require_markers=True):
    """Read the provider's complete cursor stream; never delete or truncate it."""
    if not isinstance(project_id, UUID) or not isinstance(snapshot, dict):
        raise RetirementOperationConflict('trace catalog binding invalid')
    answers = {row['job_id']: row for row in snapshot['answer_jobs']}
    ingestion = {row['job_id']: row for row in snapshot['ingestion_jobs']}
    if set(answers) & set(ingestion):
        raise RetirementOperationConflict('trace job kind conflicts')
    markers = {}
    for item in snapshot.get('attempts', []):
        if item['project_fingerprint'] != project_fingerprint:
            raise RetirementOperationConflict('trace attempt project conflicts')
        if item['job_id'] in snapshot.get('excluded_job_ids', []):
            raise RetirementOperationConflict('trace attempt epoch conflicts')
        if item['state'] == 'unknown':
            raise RetirementOperationConflict('trace delivery outcome requires reconciliation')
        prior = markers.setdefault(item['root_id'], item)
        if (prior['job_id'], prior['kind']) != (item['job_id'], item['kind']):
            raise RetirementOperationConflict('trace attempt binding conflicts')
    expected_owner = redactor.student_pseudonym(owner)
    if not expected_owner:
        raise RetirementOperationConflict('trace owner pseudonym unavailable')
    found = {}
    for run in project_roots(client, project_id, _FIELDS):
        root = str(_value(run, 'id'))
        extra = _value(run, 'extra') or {}
        metadata = extra.get('metadata') if isinstance(extra, dict) else None
        job_id = str(metadata.get('job_id') or '') if isinstance(metadata, dict) else ''
        marker = markers.get(root)
        if job_id not in answers and job_id not in ingestion and marker is None:
            if (isinstance(metadata, dict) and metadata.get('student_pseudonym') == expected_owner
                    and job_id not in snapshot.get('excluded_job_ids', [])):
                raise RetirementOperationConflict('trace source attribution unavailable')
            continue
        if not isinstance(metadata, dict):
            raise RetirementOperationConflict('trace root metadata unavailable')
        if str(_value(run, 'session_id')) != str(project_id) or _value(run, 'parent_run_id') is not None:
            raise RetirementOperationConflict('trace project binding conflicts')
        try: UUID(root)
        except ValueError as error: raise RetirementOperationConflict('trace root invalid') from error
        if str(_value(run, 'trace_id')) != root:
            raise RetirementOperationConflict('trace root binding conflicts')
        if marker is not None and marker['job_id'] != job_id:
            raise RetirementOperationConflict('trace attempt binding conflicts')
        if metadata.get('student_pseudonym') != expected_owner:
            raise RetirementOperationConflict('trace student binding conflicts')
        if job_id in answers:
            expected = redactor.redact_attributes({'conversation_ref': (site, answers[job_id]['channel_id'])})
            if (_value(run, 'name') != 'rag_answer_job'
                    or metadata.get('conversation_pseudonym') != expected.get('conversation_pseudonym')):
                raise RetirementOperationConflict('trace conversation binding conflicts')
            kind = 'answer'
        elif job_id in ingestion:
            source = ingestion[job_id]
            if (_value(run, 'name') != 'library_ingestion_job'
                    or str(metadata.get('resource_id')) != source['resource_id']
                    or str(metadata.get('version_id')) != source['version_id']):
                raise RetirementOperationConflict('trace ingestion binding conflicts')
            kind = 'ingestion'
        else:
            kind = marker['kind']
            if _value(run, 'name') != ('rag_answer_job' if kind == 'answer' else 'library_ingestion_job'):
                raise RetirementOperationConflict('trace attempt kind conflicts')
        if marker is not None and marker['kind'] != kind:
            raise RetirementOperationConflict('trace attempt kind conflicts')
        item = dict(root_id=root, job_id=job_id, kind=kind)
        if marker is not None: item['accepted_marker'] = True
        if root in found and found[root] != item:
            raise RetirementOperationConflict('trace root binding conflicts')
        found[root] = item
    missing = set(markers) - set(found)
    if require_markers:
        for root in missing:
            marker = markers[root]
            found[root] = dict(root_id=root, job_id=marker['job_id'], kind=marker['kind'], accepted_marker=True)
    return tuple(found[key] for key in sorted(found))
