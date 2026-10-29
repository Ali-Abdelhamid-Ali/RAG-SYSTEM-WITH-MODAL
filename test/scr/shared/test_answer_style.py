import pytest
from scr.shared.answer_style import is_social_turn, without_emoji
from scr.DB.schemas.native_library import outside_sources_declared, strip_outside_sources_declarations, strip_cited_sources_block, OUTSIDE_SOURCES_DECLARATIONS
from scr.stores.library.retrieval_context import apply_outside_sources_declaration

@pytest.mark.parametrize('text', ['أهلاً!', 'اهلا', 'ازيك؟', 'hello', 'شكراً'])
def test_social(text):
    assert is_social_turn(text)

@pytest.mark.parametrize('text', ['اهلا اشرح الجلوكوما', 'اشرحها', 'وماذا عن العلاج؟', 'What about the second one?'])
def test_preserve_study_and_followups(text):
    assert not is_social_turn(text)

def test_symbols_and_emoji():
    assert without_emoji('مرحبا 👋🏽 📚 Na⁺ Ca²⁺ α ± ≤ 37°C') == 'مرحبا   Na⁺ Ca²⁺ α ± ≤ 37°C'

def test_footer_and_legacy_history():
    text = apply_outside_sources_declaration(OUTSIDE_SOURCES_DECLARATIONS['ar'] + '\n\nأهلا', language='ar')
    assert text == 'أهلا\n\nالمصادر: لا توجد'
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
    run = _run_m53_library_answer(monkeypatch, question='اهلا', raw='أهلا 👋', mode=mode)
    assert not run.context_calls
    assert run.persisted[0][1]['content'] == 'أهلا\n\nالمصادر: لا توجد'

def test_native_general_answer_and_citations(monkeypatch):
    from test.scr.integrations.test_raven_job_service import _run_m53_library_answer
    run = _run_m53_library_answer(monkeypatch, raw='General answer 👋 [S99]', mode='no_context')
    assert run.persisted[0][1]['content'] == 'General answer\n\nSources: None'
    assert outside_sources_declared(run.persisted[0][1]['content'])
