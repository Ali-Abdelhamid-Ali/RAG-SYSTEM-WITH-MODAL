"""Shared native generation rejects unsupported cited literals without retry."""
import json
from hashlib import sha256
import pytest
from scr.stores.library.literal_grounding import insufficient_literal_response
from scr.stores.library.retrieval_context import apply_outside_sources_declaration
from test.scr.integrations.test_raven_job_service import _run_m53_library_answer
from scr.DB.schemas.native_library import GENERAL_KNOWLEDGE_FOOTERS

NOTES='SYNTHETIC VALIDATION ONLY. Read the attached numeric-control PDF.'
DELIVERED_CLAIM='The revision shown on page 1 of the synthetic topics PDF is revision 1, and the fictional ledger symbol that appears in ORBITAL GARDEN section 00 is "A"'

@pytest.mark.parametrize('structured',[False,True])
def test_recorded_notes_cannot_become_a_citation_for_invented_document_values(monkeypatch,structured):
    # Recorded chunk + delivered claim are observed. The appended source marker
    # and structured envelope below are test inputs, NOT recovered provider JSON.
    assert sha256(NOTES.encode()).hexdigest()=='0540641c409c57c8a4c05d5aeb0aeb610c6a6f508dcd877b1102d838b79ada4e'
    text=DELIVERED_CLAIM+' [S1].'
    raw=json.dumps({'kind':'answer','text':text,'citations':['S1']})if structured else text
    run=_run_m53_library_answer(monkeypatch,raw=raw,structured=structured,source_text=NOTES,
        question='Which revision and quoted symbol occur in the selected document?')
    assert len(run.generated)==1 and run.generated[0]['on_delta']is None
    [(_,payload)]=run.persisted
    # Student-modes plan 2026-11-09 (owner): the answer is never replaced by a
    # fixed refusal; only the marker of the claim whose values the excerpt does
    # not state is removed, so no excerpt is cited for an invented value.  (A
    # text question is free text even when the raw output is JSON-shaped.)
    assert payload['content']!=insufficient_literal_response('en')
    assert '[S1]' not in payload['content'] and '{{' not in payload['content']
    if not structured:
        assert payload['content']==DELIVERED_CLAIM+'.'
    decision=payload['answer_decision']
    assert decision.outcome=='outside_sources' and decision.source_count==1 and decision.valid_citation_count==0
    assert run.recorded[0]['cited_labels']==()
    finished=[body for event,body in run.previews if event=='generation_finished']
    assert len(finished)==1 and finished[0]['text']==payload['content']
    assert run.calls[0][0]=='mark_generation_started' and len(run.calls)==1


def test_supported_literal_answer_remains_cited_and_unmodified(monkeypatch):
    text='Revision 7 has code "ZX-42" [S1].'
    # Free text: the structured text-answer mode was removed (2026-11-02).
    run=_run_m53_library_answer(monkeypatch,raw=text,source_text='Revision 7 has code ZX-42.')
    [(_,payload)]=run.persisted
    assert 'Revision 7 has code "ZX-42"'in payload['content']
    assert payload['answer_decision'].outcome=='model'
    assert run.recorded[0]['cited_labels']==('S1',) and len(run.generated)==1
