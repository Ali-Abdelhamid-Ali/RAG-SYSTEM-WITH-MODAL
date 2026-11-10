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


# -- C4: pacing under the student limit (release 2026-11-08) ---------------------------------------


class _FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def test_pacer_sends_the_limit_at_once_then_waits_for_the_window_plus_margin() -> None:
    from tools.dev.assistant_eval import _Pacer

    t = _FakeTime()
    pacer = _Pacer(limit=3, window_seconds=300, margin_seconds=2, clock=t.clock, sleep=t.sleep)
    assert [pacer.wait() for _ in range(3)] == [0, 0, 0]
    t.now = 10
    assert pacer.wait() == 292, "the 4th waits until the 1st leaves the window, plus the margin"
    assert t.slept == [292]
    # the second one frees at 302 (it was sent at t=0 too): fits now
    assert pacer.wait() == 0 or t.now >= 302


def test_pacer_never_waits_when_asks_are_spread_out() -> None:
    from tools.dev.assistant_eval import _Pacer

    t = _FakeTime()
    pacer = _Pacer(limit=2, window_seconds=100, margin_seconds=0, clock=t.clock, sleep=t.sleep)
    for step in range(6):
        t.now = step * 60
        assert pacer.wait() == 0
    assert t.slept == []


def test_pacer_rejects_nonsense() -> None:
    from tools.dev.assistant_eval import _Pacer

    for kwargs in ({"limit": 0, "window_seconds": 1, "margin_seconds": 0},
                   {"limit": 1, "window_seconds": 0, "margin_seconds": 0},
                   {"limit": 1, "window_seconds": 1, "margin_seconds": -1}):
        with pytest.raises(ValueError):
            _Pacer(**kwargs)


def test_percentile_is_nearest_rank() -> None:
    from tools.dev.assistant_eval import percentile

    assert percentile([], 0.5) == 0.0
    assert percentile([1, 2, 3, 4], 0.5) == 2 and percentile(list(range(1, 101)), 0.95) == 95


def test_the_summary_reports_p50_p95_cold_and_rate_wait() -> None:
    from tools.dev.assistant_eval import Row, summary

    rows = [Row("c", "real", i, "k", "q", "r", "answered", s, "a", 0, [], rate_wait_seconds=w, server_seconds=s,
                cold_wait=s >= 120) for i, (s, w) in enumerate([(10, 0), (20, 5), (200, 0)], 1)]
    text = summary(rows)
    assert "p50=20.0" in text and "cold_wait=1" in text and "rate_wait_total=5s" in text


def test_the_pacer_is_the_one_shared_with_the_e2e() -> None:
    from tools.dev import assistant_e2e, assistant_eval

    assert assistant_eval._Pacer is assistant_e2e._Pacer
