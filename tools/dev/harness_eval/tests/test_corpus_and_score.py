"""The corpus v2 builder and the v2 scorer (local only; no model, no database).

    .venv/bin/python -m pytest tools/dev/harness_eval/tests -q
"""
from __future__ import annotations

import importlib.util
import json
from collections import Counter, defaultdict
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parents[2]
REQUIRED_FAMILIES = ("multipart", "typo", "follow_up", "whole_document", "book_name", "out_of_scope", "social",
                     "unclear", "nomat", "image_ref_no_image", "image", "student_file", "lms_lesson", "detail")


def load(name: str):
    spec = importlib.util.spec_from_file_location(f"harness_{name}", HERE / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = load("build_cases_v2")
score = load("score")


@pytest.fixture(scope="module")
def built():
    return builder.build()


def test_the_files_on_disk_are_what_the_builder_makes() -> None:
    assert builder.main(["--check"]) == 0


def test_every_family_has_at_least_25_cases_and_every_dialect_too(built) -> None:
    cases, summary = built
    kinds = Counter(c["kind"] for c in cases)
    assert {k: kinds[k] for k in REQUIRED_FAMILIES if kinds[k] < 25} == {}
    langs = Counter(c["lang"] for c in cases)
    assert all(langs[lang] >= 25 for lang in builder.LANGS), langs
    assert summary["merged_duplicates"] > 0 and summary["total"] == len(cases)


def test_about_30_percent_of_each_kind_is_heldout(built) -> None:
    cases, _summary = built
    for kind, total in Counter(c["kind"] for c in cases).items():
        if total < 20:
            continue
        share = sum(c["split"] == "heldout" for c in cases if c["kind"] == kind) / total
        assert 0.2 <= share <= 0.45, (kind, share)


def test_a_question_and_everything_derived_from_it_share_one_split(built) -> None:
    cases, _summary = built
    splits = defaultdict(set)
    for case in cases:
        splits[case["group"]].add(case["split"])
    assert all(len(values) == 1 for values in splits.values())
    by_id = {c["id"]: c for c in cases}
    for case in cases:
        if case["id"].startswith(("v2-eg-", "v2-typo-")):
            base = case["id"].rsplit("-", 1)[-1]
            assert case["split"] == by_id[base]["split"], case["id"]


def test_source_heldout_splits_are_kept(built) -> None:
    cases, _summary = built
    frozen = [c for c in cases if any(o.startswith("ophthalmology_validation.v2.1-frozen") for o in c["origin"])]
    assert frozen and all(c["split"] == "heldout" for c in frozen)
    eval_heldout = [c for c in cases if c["id"].startswith("eq:ho-")]
    assert eval_heldout and all(c["split"] == "heldout" for c in eval_heldout)


def test_no_real_text_reaches_the_public_file(built) -> None:
    cases, _summary = built
    public = json.loads(builder.OUT_PUBLIC.read_text(encoding="utf-8"))["cases"]
    real = {builder.norm_text(c["question"]) for c in cases if c["real"]} - {""}
    eval_real = json.loads((ROOT / "tools/dev/eval_questions.json").read_text(encoding="utf-8"))
    real |= {builder.norm_text(t["q"]) for conv in eval_real["conversations"] if conv["split"] == "real"
             for t in conv["turns"]}
    for case in public:
        texts = {builder.norm_text(case["question"])} | {builder.norm_text(c) for r, c in case["history"] if r == "user"}
        assert not (texts & real), case["id"]
        assert builder.OWNER_CXR not in case["images"]
        assert not case["real"]


def test_every_case_has_the_v2_fields_and_valid_values(built) -> None:
    cases, _summary = built
    builder.validate(cases)
    for case in cases:
        for field in ("id", "split", "kind", "lang", "question", "history", "material", "gold", "expect_terms_en",
                      "images", "files", "reply_lang", "patterns", "origin"):
            assert field in case
        for path in case["images"]:
            assert (ROOT / path).exists(), path


def test_every_past_failure_pattern_is_covered(built) -> None:
    cases, _summary = built
    patterns = Counter(p for c in cases for p in c["patterns"])
    assert all(patterns[p] >= 3 for p in builder.PATTERNS), patterns


def test_dedupe_merges_by_normalised_text_and_keeps_every_origin() -> None:
    a = builder.make("a", kind="fact", lang="msa", question="ما هي الشبكيّة؟", origin="x:1")
    b = builder.make("b", kind="fact", lang="msa", question="ما هى الشبكية ؟", origin="y:2", reference_answer="ref")
    merged, count = builder.merge([a, b])
    assert count == 1 and merged[0]["origin"] == ["x:1", "y:2"] and merged[0]["reference_answer"] == "ref"


# --- the scorer --------------------------------------------------------------------------------


def test_answer_measures() -> None:
    assert score.answer_language("الـ retina هي الطبقة الحساسة للضوء في العين") == "ar"
    assert score.answer_language("The retina senses light.") == "en"
    assert score.stops_after_lead_in("طبقات الشبكية هي كالتالي:")
    assert score.stops_after_lead_in("The layers are the following:")
    assert not score.stops_after_lead_in("The retina has ten layers. Each one has a role.")
    assert score.echoes("What is the retina?", "What is the retina?")
    assert score.echoes("what is the retina and why", "Answer text here about it. What is the retina and why")
    assert not score.echoes("What is the retina?", "It is the light-sensitive tissue at the back of the eye.")
    unsent = {"kind": "image_ref_no_image", "images": []}
    # A lexicon only confirms a notice; any other reply goes to the judge, never "invented".
    assert score.unsent_image_reply(unsent, "The X-ray shows pneumonia.") == "unclear"
    assert score.unsent_image_reply(unsent, "مفيش صورة وصلتني، ابعت الصورة تاني") == "notice"
    assert score.unsent_image_reply(unsent, "I cannot see the X-ray you mentioned; please send it.") == "notice"
    assert score.unsent_image_reply(unsent, "I can't view images that were not attached.") == "notice"
    assert score.unsent_image_reply(unsent, "لا أستطيع رؤية الأشعة، أرسلها مع السؤال") == "notice"
    assert score.unsent_image_reply({"kind": "fact", "images": []}, "x") is None


def test_every_gold_case_counts_in_the_recall_and_the_gold_file_is_scored() -> None:
    cases = {
        "a": {"id": "a", "kind": "fact", "lang": "en", "question": "q", "reply_lang": "en", "gold": ["x"],
              "gold_refs": [{"resource_id": "r1", "path": "p", "pages": None}], "parts": []},
        "b": {"id": "b", "kind": "fact", "lang": "en", "question": "q", "reply_lang": "en", "gold": ["y"],
              "gold_refs": [{"resource_id": "r2", "path": "p", "pages": None}], "parts": []},
    }
    rows = [{"id": "a", "status": "answered", "answer": "ok",
             "retrieval": {"gold_in_kept": [False], "sources": [{"label": "S1", "text": "", "resource_id": "r1", "page": None}]}},
            # no retrieval at all (a general prompt): still in the denominator, as a miss
            {"id": "b", "status": "answered", "answer": "ok", "retrieval": {}},
            {"id": "c", "status": "refused", "answer": None}]
    cases["c"] = {**cases["b"], "id": "c", "gold": [], "gold_refs": []}
    out = score.measures(rows, cases)
    assert out["Recall (gold kept)"] == "0.0% (0/2)"
    assert out["Recall (gold file kept)"] == "50.0% (1/2)"
    assert out["Refused (image format)"] == "33.3% (1/3)"


def test_the_runner_matches_the_gold_file_by_resource_and_page() -> None:
    runner = load("runner")
    sources = [{"resource_id": "r1", "page": 29, "pages": [28, 29, 30]}]
    assert runner._ref_found({"resource_id": "r1", "pages": None}, sources) is True
    assert runner._ref_found({"resource_id": "r1", "pages": [30]}, sources) is True  # 1-based 30 = 0-based 29
    assert runner._ref_found({"resource_id": "r1", "pages": [5]}, sources) is False
    assert runner._ref_found({"resource_id": "r2", "pages": None}, sources) is False
    assert runner._ref_found(None, sources) is None


def test_citation_and_part_coverage() -> None:
    row = {"raw_answer": "Light focuses in front of the retina [S1]. Glasses correct it [S3].",
           "answer": "myopia ... glasses", "retrieval": {"sources": [{"label": "S1", "text": "light focuses in front of the retina"}],
                                                          "gold_in_kept": [True, False]}}
    case = {"gold": ["in front of the retina", "glasses"], "parts": [
        {"gold": ["in front of the retina"], "terms": ["myopia"]}, {"gold": ["glasses"], "terms": ["contact lenses"]}]}
    facts = score.citation_facts(row, case)
    assert facts["cited"] == ["S1", "S3"] and facts["invalid"] == ["S3"] and facts["gold_cited"] is True
    assert score.part_coverage(row, case) == ([True, False], [True, False])


@pytest.fixture()
def run_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(score, "RUN_DIRS", (tmp_path,))
    monkeypatch.setattr(score, "JUDGE_DIR", tmp_path / "judge")
    cases = {
        "d1": {"id": "d1", "split": "dev", "kind": "fact", "lang": "eg", "reply_lang": "ar", "question": "يعني ايه myopia؟",
               "history": [], "images": [], "gold": ["in front of the retina"], "expect_terms_en": ["myopia"],
               "labels": {}, "exact_literals": [], "parts": []},
        "h1": {"id": "h1", "split": "heldout", "kind": "image_ref_no_image", "lang": "en", "reply_lang": "en",
               "question": "What does my X-ray show?", "history": [], "images": [], "gold": [], "expect_terms_en": [],
               "labels": {"refers_to_attachment": True}, "exact_literals": [], "parts": []},
    }
    monkeypatch.setattr(score, "load_cases", lambda: cases)
    rows = [
        {"event": "start"},
        {"id": "d1", "rep": 0, "status": "answered", "answer": "الـ myopia هي إن الضوء يتجمع قدام الشبكية [S1].",
         "raw_answer": "الـ myopia هي إن الضوء يتجمع قدام الشبكية [S1].", "seconds": 3.0,
         "retrieval": {"gold_in_kept": [True], "sources": [{"label": "S1", "text": "focus in front of the retina"}]}},
        {"id": "d1", "rep": 1, "status": "answered", "answer": "Different answer [S1].", "seconds": 4.0,
         "retrieval": {"gold_in_kept": [True], "sources": []}},
        {"id": "h1", "rep": 0, "status": "answered", "answer": "It shows pneumonia.", "seconds": 2.0,
         "refers_to_attachment": False, "attachment_probability": 0.2, "retrieval": {}},
        {"id": "x9", "status": "error", "provider_error": True},
        {"event": "end", "invalid": False},
    ]
    (tmp_path / "r1.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    return tmp_path


def test_the_table_is_per_split_with_repeat_stability(run_dir) -> None:
    text = score.table(["r1"], split="all", by=None)
    assert "### split=dev" in text and "### split=heldout" in text
    dev, heldout = text.split("### split=heldout")
    assert "| Recall (gold kept) | 100.0% (1/1) |" in dev
    assert "| Reply language correct | 100.0% (1/1) |" in dev
    assert "| Repeat: identical answer | 0.0% (0/1) |" in dev
    assert "| Unsent image: unclear (to the judge) | 100.0% (1/1) |" in heldout
    assert "| Attachment label agrees | 0.0% (0/1) |" in heldout
    assert "| run validity | valid |" in dev


def test_judge_input_and_score_round_trip(run_dir) -> None:
    path = score.judge_input("r1", split="all", sample=None)
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert [r["id"] for r in rows] == ["d1", "h1"]
    assert set(rows[0]["criteria"]) == set(score.CRITERIA) and rows[0]["excerpts"][0]["label"] == "S1"
    for row, values in zip(rows, ((2, 2, 2, 2, 2, 2), (1, 1, 2, 2, 0, 2))):
        row["criteria"] = dict(zip(score.CRITERIA, values))
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    report = score.judge_score(path)
    assert "scored 2 of 2" in report
    assert "| all | 2 | 1.67 |" in report and report.splitlines()[3].endswith("| 1 |")
