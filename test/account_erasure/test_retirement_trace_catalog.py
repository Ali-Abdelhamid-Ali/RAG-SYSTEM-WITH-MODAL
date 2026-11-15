"""Metadata-only trace scan exhausts the provider cursor and checks exact ownership."""
from types import SimpleNamespace
from uuid import uuid4
import pytest
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_trace_catalog import scan_trace_roots


class Redactor:
    def student_pseudonym(self, owner): return 'student-pseudo'
    def redact_attributes(self, value): return {'conversation_pseudonym': 'conversation-pseudo'}


def test_all_pages_include_answer_and_all_ingestion_attempts():
    project, answer, ingest, resource, version = (uuid4() for _ in range(5))
    snapshot = {'answer_jobs': [{'job_id':str(answer), 'channel_id':'channel'}],
                'ingestion_jobs':[{'job_id':str(ingest), 'resource_id':str(resource), 'version_id':str(version)}]}
    def run(job, name, **metadata):
        ident = uuid4()
        return SimpleNamespace(id=ident, trace_id=ident, session_id=project, parent_run_id=None, name=name,
            extra={'metadata': {'job_id':str(job), 'student_pseudonym':'student-pseudo', **metadata}})
    rows=[run(answer, 'rag_answer_job', conversation_pseudonym='conversation-pseudo')]
    rows += [run(ingest, 'library_ingestion_job', resource_id=str(resource), version_id=str(version)) for _ in range(140)]
    class Client:
        def request_with_retries(self, method, path, **kwargs):
            return SimpleNamespace(json=lambda: {'runs': rows})
    found=scan_trace_roots(Client(), project_id=project, snapshot=snapshot, owner='owner', site='site', redactor=Redactor())
    assert len(found)==141 and sum(row['kind']=='ingestion' for row in found)==140


def test_owner_or_project_mismatch_fails_and_does_not_create_completion():
    project, ident, job = uuid4(), uuid4(), uuid4()
    snapshot={'answer_jobs':[{'job_id':str(job),'channel_id':'channel'}], 'ingestion_jobs':[]}
    row=SimpleNamespace(id=ident,trace_id=ident,session_id=project,parent_run_id=None,name='rag_answer_job',
        extra={'metadata':{'job_id':str(job),'student_pseudonym':'foreign','conversation_pseudonym':'conversation-pseudo'}})
    class Client:
        def request_with_retries(self, method, path, **kwargs):
            return SimpleNamespace(json=lambda: {'runs': [row]})
    with pytest.raises(RetirementOperationConflict):
        scan_trace_roots(Client(),project_id=project,snapshot=snapshot,owner='owner',site='site',redactor=Redactor())


def test_unattributed_root_refuses_but_known_other_epoch_is_preserved():
    project, root, old_job = uuid4(), uuid4(), uuid4()
    row=SimpleNamespace(id=root,trace_id=root,session_id=project,parent_run_id=None,name='rag_answer_job',
        extra={'metadata':{'job_id':str(old_job),'student_pseudonym':'student-pseudo'}})
    class Client:
        def request_with_retries(self, method, path, **kwargs):
            return SimpleNamespace(json=lambda: {'runs': [row]})
    snapshot={'answer_jobs':[], 'ingestion_jobs':[], 'excluded_job_ids':[str(old_job)]}
    assert scan_trace_roots(Client(),project_id=project,snapshot=snapshot,owner='owner',site='site',redactor=Redactor()) == ()
    snapshot['excluded_job_ids']=[]
    with pytest.raises(RetirementOperationConflict):
        scan_trace_roots(Client(),project_id=project,snapshot=snapshot,owner='owner',site='site',redactor=Redactor())


def test_cursor_pages_and_invalid_empty_page():
    from scr.stores.access.retirement_trace_pages import project_roots
    import json
    class Client:
        def request_with_retries(self, method, path, **kwargs):
            body = json.loads(kwargs['request_kwargs']['data'])
            page = {'runs': [1], 'cursors': {'next': 'next'}} if 'cursor' not in body else {'runs': [2]}
            return SimpleNamespace(json=lambda: page)
    assert list(project_roots(Client(), uuid4(), [])) == [1, 2]
    class Invalid(Client):
        def request_with_retries(self, *args, **kwargs):
            return SimpleNamespace(json=lambda: {'runs': [], 'cursors': {'next': 'next'}})
    with pytest.raises(RetirementOperationConflict):
        list(project_roots(Invalid(), uuid4(), []))


def test_unrelated_malformed_root_does_not_block_subject():
    project = uuid4()
    row = SimpleNamespace(id=uuid4(), trace_id=None, session_id=project, parent_run_id=None,
                          extra={'metadata': {'student_pseudonym': 'other'}})
    class Client:
        def request_with_retries(self, *args, **kwargs):
            return SimpleNamespace(json=lambda: {'runs': [row]})
    assert scan_trace_roots(Client(), project_id=project, snapshot={'answer_jobs': [], 'ingestion_jobs': []},
                            owner='owner', site='site', redactor=Redactor()) == ()
