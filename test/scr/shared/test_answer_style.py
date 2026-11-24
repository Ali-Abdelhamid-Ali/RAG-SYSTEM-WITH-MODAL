import pytest
import json

from scr.shared.answer_style import without_emoji
from scr.DB.schemas.native_library import outside_sources_declared, strip_outside_sources_declarations, strip_cited_sources_block, OUTSIDE_SOURCES_DECLARATIONS
from scr.stores.library.retrieval_context import apply_outside_sources_declaration
from scr.DB.schemas.native_library import GENERAL_KNOWLEDGE_FOOTERS

def test_symbols_and_emoji():
    assert without_emoji('مرحبا 👋🏽 📚 Na⁺ Ca²⁺ α ± ≤ 37°C') == 'مرحبا   Na⁺ Ca²⁺ α ± ≤ 37°C'

def test_footer_and_legacy_history():
    text = apply_outside_sources_declaration(OUTSIDE_SOURCES_DECLARATIONS['ar'] + '\n\nأهلا', language='ar')
    assert text == 'أهلا\n\n' + GENERAL_KNOWLEDGE_FOOTERS['no_match']['ar']
    assert apply_outside_sources_declaration(text, language='ar') == text
    assert outside_sources_declared(text)
    assert strip_outside_sources_declarations(text) == 'أهلا'
    assert outside_sources_declared(OUTSIDE_SOURCES_DECLARATIONS['ar'] + '\n\nأهلا')

@pytest.mark.parametrize('block', ['\n\nالمصادر:\n• الدرس', '\n\n📚 المصادر:\n📝 الدرس'])
def test_old_and_new_sources_history(block):
    assert strip_cited_sources_block('الرد' + block) == 'الرد'

@pytest.mark.parametrize('mode', ['plain', 'sourced'])
def test_native_greeting_skips_retrieval_and_saves_footer(monkeypatch, mode):
    from test.scr.integrations.test_raven_job_service import _run_m53_library_answer
    # 2026-11-05 (plan C1): the turn analysis, not a greeting list, says "social".
    social = json.dumps({'turn_type': 'social', 'refers_to_attachment': False, 'refers_to_selected_material': False})
    run = _run_m53_library_answer(monkeypatch, question='اهلا', raw='أهلا 👋', mode=mode, turn=social)
    assert not run.context_calls
    assert 'greeting, thanks, agreement' in run.generated[0]['messages'][0].content
    # 2026-11-05: a greeting closes with no footer about its source.
    assert run.persisted[0][1]['content'] == 'أهلا'

def test_native_general_answer_and_citations(monkeypatch):
    from test.scr.integrations.test_raven_job_service import _run_m53_library_answer
    run = _run_m53_library_answer(monkeypatch, raw='General answer 👋 [S99]', mode='no_context')
    # Student-modes plan 2026-11-09 (owner): no fixed footer.
    from scr.DB.schemas.native_library import MATERIAL_NO_MATCH_LEADS
    # Owner decision 2026-11-19: a chosen material with no match opens with the fixed line.
    assert run.persisted[0][1]['content'] == MATERIAL_NO_MATCH_LEADS["en"] + "\n\nGeneral answer"
    assert not outside_sources_declared(run.persisted[0][1]['content'])
