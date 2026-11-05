"""``clean_history_answer``: the assistant text the next prompt may see (plan W1, 2026-11-05)."""

from __future__ import annotations

from scr.DB.schemas.native_library import clean_history_answer


def clean(text: str) -> str:
    return clean_history_answer(text, loop_ngram_words=8, loop_min_repeats=3)


def test_raven_plain_content_loses_its_collapsed_sources_line_and_marks():
    # Raven's ``content`` of a delivered reply: RLM in front, line breaks gone.
    assert clean("‏وظيفة القرنية الأساسية هي توجيه الضوء نحو العين.  المصادر: لا توجد") == (
        "وظيفة القرنية الأساسية هي توجيه الضوء نحو العين."
    )


def test_a_doubled_sources_line_is_removed_entirely():
    assert clean("‏لا توجد معلومات في هذا الملف. المصادر: لا توجد  المصادر: لا توجد") == "لا توجد معلومات في هذا الملف."


def test_a_collapsed_cited_block_is_removed():
    text = "‏القرنية شفافة ⁦{{1}}⁩. المصادر: • {{1}}Clinical Ophthalmology — ص 44 • {{2}}Kanski — ص 12"
    assert clean(text) == "القرنية شفافة {{1}}."


def test_the_stored_form_and_english_footer_are_removed():
    assert clean("The cornea is the clear front surface.\n\nSources: None") == "The cornea is the clear front surface."
    assert clean("الإجابة.\n\nالمصادر:\n• {{1}}Book — ص 3") == "الإجابة."


def test_a_looping_reply_is_cut_before_it_reaches_the_next_prompt():
    loop = "تشريح العين يشمل عدة أجزاء، منها: 1. القرنية: طبقة شفافة. " + " ".join(
        f"{n}. الجسم النقطي: وهو الجزء الداخلي للعين، ويحتوي على العدسة." for n in range(2, 12)
    ) + "  المصادر: لا توجد"
    cleaned = clean(loop)
    assert cleaned.count("الجسم النقطي") == 1
    assert "المصادر" not in cleaned


def test_a_reply_without_any_of_it_is_unchanged():
    assert clean("Plain answer with no footer.") == "Plain answer with no footer."
