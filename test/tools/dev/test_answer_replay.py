"""The replay tool builds production prompts and scores answers offline (plan 2026-11-08)."""

from __future__ import annotations

import base64
import json
import re

from scr.shared.answer_quality import AnswerQualitySettings
from scr.shared.prompts import style
from tools.dev import answer_replay as replay


def test_the_bundle_is_the_runner_with_its_prompts_prepended():
    profiles = replay.load_profiles(replay.PROFILES, ["current", "model_card"])
    items = replay.build_items(replay.load_cases(replay.CASES, with_eval=False), profiles, [7, 8])
    script = replay.bundle(items, concurrency=2)
    encoded = re.match(r"BUNDLE_B64 = '([^']+)'\n", script).group(1)
    payload = json.loads(base64.b64decode(encoded))
    assert payload["concurrency"] == 2 and len(payload["items"]) == len(items)
    assert script.endswith(replay.RUNNER.read_text(encoding="utf-8"))
    # Greedy runs once; a sampled profile once per seed.
    seeds = {(item["profile"], item["seed"]) for item in items}
    assert ("current", None) in seeds and ("model_card", 7) in seeds and ("model_card", 8) in seeds


def test_the_poisoned_history_is_replayed_as_stored_and_as_now_cleaned():
    case = next(case for case in replay.load_cases(replay.CASES, with_eval=False) if case["id"] == "poisoned-2304dd01")
    variants = replay.history_variants(case["history"])
    assert sum(role == "assistant" for role, _ in variants["raw"]) == 3
    assert [role for role, _ in variants["cleaned"]] == ["user", "user", "user"]


def test_prompts_are_the_production_builders():
    plain = replay.build_messages(path="plain", question="What is the cornea?", history=[])
    assert plain[0] == {"role": "system", "content": style.PLAIN_SYSTEM}
    # The same builder as the dispatcher (plan 2026-11-08 A5): the turn closes with the language rule.
    # Harness² L2 (2026-11-09): the language rule is a labelled line before the question.
    assert plain[-1]["content"] == ("Answer instructions (follow them; never repeat or translate them in the answer): "
                                    "(No image was sent with this message.) Reply only in English, whatever the topic, "
                                    "even when the message is off-topic, unclear or a greeting. In an Arabic reply keep "
                                    "every medical term and name in English.\nWhat is the cornea?")
    outside = replay.build_messages(path="outside", question="ما هي القرنية؟", history=[("user", "سؤال")])
    assert outside[0]["role"] == "system" and outside[-1]["role"] == "user" and "ما هي القرنية؟" in outside[-1]["content"]


def test_scoring_flags_the_screenshot_loop_and_passes_a_sound_answer():
    loop = json.loads((replay.CASES).read_text(encoding="utf-8"))["cases"][0]["history"][3][1].split("\n\n")[0]
    rows = [
        {"profile": "current", "history": "raw", "question": "اشرح تشريح العين", "kind": "detail", "http": 200,
         "finish_reason": "stop", "completion_tokens": 90, "answer": loop},
        {"profile": "current", "history": "cleaned", "question": "What is the cornea?", "kind": "definition", "http": 200,
         "finish_reason": "stop", "completion_tokens": 40,
         "answer": "The cornea is the clear front window of the eye; it bends light toward the lens and protects the eye."},
    ]
    summary = replay.summarize(rows, AnswerQualitySettings())
    assert summary["current|raw"]["degenerate"] == 1
    assert summary["current|cleaned"]["degenerate"] == 0 and summary["current|cleaned"]["mean_tokens"] == 40


def test_unknown_profiles_stop_the_run():
    import pytest

    with pytest.raises(SystemExit):
        replay.load_profiles(replay.PROFILES, ["missing"])
