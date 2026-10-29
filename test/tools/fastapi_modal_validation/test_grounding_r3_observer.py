"""Contract readiness is distinct from citation cardinality; no runtime calls."""
import hashlib
import pytest
from tools.fastapi_modal_validation import grounding_r3_observer as o,scenario_acceptance as s,validate as v
from scr.integrations.raven_chat_service import RavenLibraryCitationsResponse


def test_actual_question_citations_response_default_is_ready_empty():
    assert RavenLibraryCitationsResponse(citations=[]).model_dump()==dict(state='available',citations=[])


def answer():
    return dict(id=o.EXPECTED_JOB,state='delivered',internal_marker_absent=True,synthetic_answer=s.GROUNDING_REFUSAL,
        answer_sha256=hashlib.sha256(s.GROUNDING_REFUSAL.encode()).hexdigest(),sources=[dict(resource_id='notes',cited=False)],
        decision=dict(valid_citation_count=0,outcome='outside_sources'))


def test_existing_observer_requires_delivered_hash_exact_refusal_and_ready_empty(monkeypatch):
    monkeypatch.setattr(s,'deterministic_job_id',lambda *args:o.EXPECTED_JOB)
    current=dict(site='raven.localhost',channel='own',question_message_id='synthetic-deleted-grounding-r3-question')
    terminal=dict(job_id=o.EXPECTED_JOB,status='delivered');a=answer();ready=dict(state='available',citations=[])
    o.verify_existing(current,terminal,a,ready)
    for citations in (dict(state='none',citations=[]),dict(state='pending',citations=[]),dict(state='available',citations=[dict(title='invented')])):
        with pytest.raises(v.Refused):o.verify_existing(current,terminal,a,citations)
    for changed in (dict(a,id='other'),dict(a,state='uncertain'),dict(a,answer_sha256='0'*64),dict(a,synthetic_answer='Revision 1 symbol A')):
        with pytest.raises(v.Refused):o.verify_existing(current,terminal,changed,ready)


def test_observer_has_no_initial_question_call_and_only_explicit_duplicate_route():
    import ast
    from pathlib import Path
    tree=ast.parse(Path(o.__file__).read_text())
    assert not any(isinstance(n,ast.Attribute)and n.attr=='question'for n in ast.walk(tree))
    func=next(n for n in tree.body if isinstance(n,ast.FunctionDef)and n.name=='observe')
    blocks=[n for n in ast.walk(func)if isinstance(n,ast.If)and isinstance(n.test,ast.Name)and n.test.id=='repeat_existing']
    calls=[n for n in ast.walk(func)if isinstance(n,ast.Call)and isinstance(n.func,ast.Name)and n.func.id=='post'and n.args and isinstance(n.args[0],ast.Constant)and n.args[0].value=='/v1/raven/jobs']
    assert len(calls)==1 and any(calls[0]in list(ast.walk(b))for b in blocks)
