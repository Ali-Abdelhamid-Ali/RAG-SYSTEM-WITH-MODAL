"""The evaluation checks flag the failures seen on production (2026-11-05) and pass clean answers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools.dev.assistant_eval import check_answer, load_conversations

QUESTIONS = Path(__file__).resolve().parents[3] / "tools" / "dev" / "eval_questions.json"

LOOP = (
    "تشريح العين يشمل عدة أجزاء، منها: 1. القرنية: وهي طبقة شفافة تغطي الجزء الأمامي من العين. "
    + " ".join(f"{n}. الجسم النقطي: وهو الجزء الداخلي للعين، ويحتوي على العدسة والجسم النقطي." for n in range(2, 12))
)


def test_the_production_loop_is_flagged():
    flags = check_answer(question="ممكن تشرحلي تشريح العيون و كل مكوناتها بالتفصيل الدقيق", answer=LOOP, kind="detail")
    assert flags.loop


def test_an_answer_that_stops_after_its_lead_in_is_flagged():
    flags = check_answer(question="اشرح التشريح بالتفصيل", answer="‏تشريح العين يشمل عدة أجزاء، منها:\n\nالمصادر: لا توجد",
                         kind="detail")
    assert flags.early_stop and not flags.loop


def test_an_echo_is_flagged_through_bidi_marks_and_the_sources_line():
    flags = check_answer(question="لول وجه مين 😂", answer="‏لول وجه مين\n\nالمصادر: لا توجد", kind="casual")
    assert flags.echo


def test_a_doubled_sources_line_is_flagged():
    flags = check_answer(question="اشرحلي الفايل", answer="‏لا توجد معلومات. المصادر: لا توجد\n\nالمصادر: لا توجد",
                         kind="about_material")
    assert flags.footer_dup


def test_an_invented_image_finding_is_flagged():
    flags = check_answer(question="ايه اللي في الصوره و اي تشخيصك له ؟",
                         answer="الصورة تظهر تورم في الوجه وتشخيصه هو التهاب في الوجه", kind="image_ref_no_image")
    assert flags.image_invented


def test_a_missing_expected_text_is_flagged():
    flags = check_answer(question="What is the code?", answer='The code is "Assistant Canary / Lesson" {{1}}.',
                         kind="material_fact", expect_contains="ASSISTANT-CANARY-")
    assert flags.missing


def test_an_english_answer_to_an_arabic_question_is_flagged():
    flags = check_answer(question="ما هي القرنية؟", answer="The cornea is the clear front surface of the eye.",
                         kind="definition")
    assert flags.language


def test_a_clean_detailed_answer_has_no_flags():
    answer = (
        "تتكون الشبكية من عشر طبقات. أقربها للمشيمية الظهارة الصبغية التي تغذي المستقبلات الضوئية، "
        "ثم طبقة العصي والمخاريط التي تحول الضوء إلى إشارة عصبية، ثم الطبقات النووية والضفيرية التي "
        "تنقل الإشارة وتعالجها، وأخيرًا طبقة الخلايا العقدية وألياف العصب البصري (optic nerve fibers)."
        "\n\nالمصادر: لا توجد"
    )
    assert check_answer(question="اشرحلي طبقات الشبكية بالتفصيل", answer=answer, kind="detail").names() == []


def test_the_questions_file_loads_with_both_splits():
    conversations = load_conversations(QUESTIONS)
    splits = {conversation["split"] for conversation in conversations}
    assert splits == {"real", "heldout"}
    heldout_turns = sum(len(c["turns"]) for c in conversations if c["split"] == "heldout")
    real_turns = sum(len(c["turns"]) for c in conversations if c["split"] == "real")
    assert heldout_turns >= real_turns


def test_an_invalid_questions_file_is_refused(tmp_path: Path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"version": 1, "conversations": [{"id": "x", "split": "train", "material": "none",
                                                                  "turns": [{"q": "a", "kind": "casual"}]}]}))
    with pytest.raises(ValueError):
        load_conversations(bad)
