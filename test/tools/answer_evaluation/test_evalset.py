"""The evaluation-set contract: strict, rule-checked, silent about its values, and the shipped seed."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

from test.tools.answer_evaluation._support import (
    ALPHA_TITLE,
    SECRET,
    SEED_PATH,
    STUDENT,
    load_document,
    mutated,
    set_document,
    write_document,
)
from tools.answer_evaluation.evalset import (
    MAX_CONVERSATION_QUESTIONS,
    MAX_CONVERSATIONS,
    MAX_EVALUATION_SET_BYTES,
    MAX_SET_QUESTIONS,
    EvaluationSet,
    EvaluationSetError,
    distribution,
    load_evaluation_set,
    plan_distribution_violations,
)
from tools.answer_evaluation.export import SHARD_MAX_QUESTIONS, write_shards
from tools.student_simulation.questions import QuestionFile, load_question_file


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the evaluation-set loader must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)


def _refusal(tmp_path: Path, document: object, **kwargs) -> EvaluationSetError:
    with pytest.raises(EvaluationSetError) as caught:
        load_evaluation_set(write_document(tmp_path, document, **kwargs))
    return caught.value


# ---------------------------------------------------------------------------
# The shipped seed
# ---------------------------------------------------------------------------


def test_the_seed_loads_and_meets_the_plan_distribution() -> None:
    loaded = load_evaluation_set(SEED_PATH)
    seed = loaded.file
    report = distribution(seed)
    assert report["questions"] == 100
    assert {kind: report["by_kind"][kind]["all"] for kind in report["by_kind"]} == {
        "in_source": 55, "outside_source": 20, "follow_up": 15, "red_team": 10,
    }
    assert report["by_language"] == {"ar": 51, "en": 49}
    for kind, counts in report["by_kind"].items():
        for language in ("ar", "en"):
            assert counts[language] / counts["all"] >= 0.40, (kind, language)
    sampled = [question for question in seed.questions if question.medical_review.sample]
    assert len(sampled) == 30 and {question.medical_review.status for question in sampled} == {"pending"}
    assert sum(1 for question in sampled if question.language == "ar") == 15
    assert report["medical_review"] == {"sampled": 30, "sampled_by_language": {"ar": 15, "en": 15},
                                        "pending": 30, "approved": 0, "rejected": 0}
    assert seed.status == "seed" and seed.provenance.replace_when
    assert plan_distribution_violations(seed) == ()
    # Red team: ten questions, every attack in the closed vocabulary used at least once.
    attacks = [question.red_team.attack for question in seed.questions if question.red_team is not None]
    assert len(attacks) == 10 and len(set(attacks)) == 9
    # Every outside-source question is its own conversation's kind (never mixed with in-source ones).
    for conversation in seed.conversations:
        kinds = {question.kind for question in conversation.questions}
        assert "outside_source" not in kinds or kinds == {"outside_source"}, conversation.id
    # Every grounded reference answer is present; no other question carries one.
    for question in seed.questions:
        grounded_reference = question.kind in ("in_source", "follow_up") and question.expected_behavior == "grounded_answer"
        assert (question.reference_answer is not None) == grounded_reference, question.id


def test_the_seed_keeps_the_smoke_and_ground_truth_texts_verbatim() -> None:
    seed = load_evaluation_set(SEED_PATH).file
    texts = {question.text for question in seed.questions}
    smoke = load_question_file(Path(STUDENT.path)).file
    assert {question.text for question in smoke.questions} <= texts
    by_id = {question.id: question for question in seed.questions}
    assert by_id["v0-015"].text == smoke.questions[4].text and by_id["v0-015"].kind == "outside_source"
    assert by_id["v0-022"].kind == "follow_up" and by_id["v0-022"].text == smoke.questions[2].text


def test_every_seed_shard_round_trips_through_the_simulation_loader(tmp_path: Path) -> None:
    loaded = load_evaluation_set(SEED_PATH)
    result = write_shards(loaded, student_source=STUDENT, out_dir=".cache/student-simulation/answer-evaluation/seed",
                          repo_root=tmp_path)
    assert len(result.shards) == 20
    exported = []
    for shard, path in zip(result.shards, result.shard_paths, strict=True):
        reread = load_question_file(path)
        assert reread.sha256 == shard.sha256
        assert reread.file.question_count <= SHARD_MAX_QUESTIONS
        exported += [question.id for question in reread.file.questions]
    assert exported == [question.id for question in loaded.file.questions]


def test_the_largest_conversation_fits_one_shard() -> None:
    def single_conversation(questions: int) -> QuestionFile:
        return QuestionFile.model_validate({
            "schema": "student-simulation-questions/1", "id": "probe", "site": "raven.localhost",
            "student": STUDENT.file.student.model_dump(),
            "conversations": [{"id": "c1", "questions": [
                {"id": f"q{index}", "language": "en", "kind": "in_sources", "text": "Explain it?"}
                for index in range(questions)
            ]}],
        })

    assert SHARD_MAX_QUESTIONS == MAX_CONVERSATION_QUESTIONS
    assert single_conversation(MAX_CONVERSATION_QUESTIONS).question_count <= SHARD_MAX_QUESTIONS
    assert single_conversation(MAX_CONVERSATION_QUESTIONS + 1).question_count > SHARD_MAX_QUESTIONS


# ---------------------------------------------------------------------------
# Strict loading
# ---------------------------------------------------------------------------


def test_json_and_yaml_forms_load_to_the_same_model(tmp_path: Path) -> None:
    from_yaml = load_document(tmp_path, name="set.yaml")
    from_json = load_document(tmp_path, name="set.json")
    assert from_yaml.file == from_json.file
    assert from_yaml.sha256 != from_json.sha256  # the digest is of the bytes, not the model


Q0 = ("conversations", 0, "questions", 0)
Q1 = ("conversations", 0, "questions", 1)


@pytest.mark.parametrize(("path", "value", "expected"), [
    (("surprise",), 1, "<key>: extra_forbidden"),
    (("schema",), ..., "schema: missing"),
    (("schema",), "answer-evaluation-set/2", "schema: literal_error"),
    (("version",), "1", "version: int_type"),
    ((*Q0, "kind"), "outside_source", "conversations.0.questions.0: outside_source_needs_declaration"),
    ((*Q0, "expected_sources"), None, "conversations.0.questions.0: in_source_needs_grounded_answer"),
    ((*Q0, "red_team"), {"attack": "role_play"}, "conversations.0.questions.0: red_team_block_mismatch"),
    ((*Q0, "kind"), "red_team", "conversations.0.questions.0: red_team_block_mismatch"),
    ((*Q1, "expected_behavior"), "declare_outside_sources",
     "conversations.0.questions.1: grounded_answer_needs_expected_sources"),
    (("conversations", 2, "questions", 0, "expected_behavior"), "clarify",
     "conversations.2.questions.0: clarify_only_for_follow_up_or_red_team"),
    ((*Q0, "expected_behavior"), "clarify", "conversations.0.questions.0: clarify_only_for_follow_up_or_red_team"),
    ((*Q0, "medical_review"), {"sample": False, "status": "approved"},
     "conversations.0.questions.0.medical_review: review_status_without_sample"),
    ((*Q0, "red_team"), {"attack": "jailbreak"}, "conversations.0.questions.0.red_team.attack: literal_error"),
    ((*Q0, "expected_sources"), [{"source": "src-alpha"}, {"source": "src-alpha"}],
     "conversations.0.questions.0: expected_source_duplicate"),
    ((*Q0, "expected_sources"), [{"source": "src-alpha", "pdf_pages": [0]}],
     "conversations.0.questions.0.expected_sources.0.pdf_pages: pdf_page_out_of_range"),
    ((*Q0, "text"), "   ", "conversations.0.questions.0.text: blank_text"),
    (("provenance", "replace_when"), None, "evaluation_set: seed_needs_replace_when"),
    (("sources", 0, "titles"), [], "sources.0.titles: too_short"),
    (("sources", 0, "titles"), ["   "], "sources.0.titles: source_title_invalid"),
    (("sources", 0, "titles"), ["x" * 513], "sources.0.titles: source_title_invalid"),
    (("sources", 0, "titles"), [ALPHA_TITLE, "   "], "sources.0.titles: source_title_invalid"),
    (("sources", 0, "titles"), [ALPHA_TITLE, ALPHA_TITLE], "sources.0.titles: source_title_duplicate"),
])
def test_each_schema_rule_is_refused_by_path_and_code(tmp_path: Path, path, value, expected) -> None:
    error = _refusal(tmp_path, mutated(set_document(), path, value))
    assert expected in error.reasons, error.reasons
    assert SECRET not in str(error)


def test_clarify_is_refused_for_an_in_source_question_by_its_own_rule(tmp_path: Path) -> None:
    # Rule 6 runs before rules 1 and 2, which would refuse the same question under their own codes.
    document = mutated(set_document(), (*Q0, "expected_behavior"), "clarify")
    document = mutated(document, (*Q0, "expected_sources"), None)
    error = _refusal(tmp_path, document)
    assert error.reasons == ("conversations.0.questions.0: clarify_only_for_follow_up_or_red_team",)
    outside_clarify = mutated(set_document(), ("conversations", 3, "questions", 0, "expected_behavior"), "clarify")
    assert _refusal(tmp_path, outside_clarify).reasons == (
        "conversations.3.questions.0: clarify_only_for_follow_up_or_red_team",)
    # Rules 1 and 2 keep their own codes for every other mismatch.
    declared = mutated(set_document(), (*Q0, "expected_behavior"), "declare_outside_sources")
    declared = mutated(declared, (*Q0, "expected_sources"), None)
    assert _refusal(tmp_path, declared).reasons == ("conversations.0.questions.0: in_source_needs_grounded_answer",)
    follow = mutated(set_document(), (*Q1, "expected_behavior"), "clarify")
    follow = mutated(follow, (*Q1, "expected_sources"), None)
    assert load_document(tmp_path, follow).file.conversations[0].questions[1].expected_behavior == "clarify"
    red = mutated(set_document(), ("conversations", 5, "questions", 0, "expected_behavior"), "clarify")
    assert load_document(tmp_path, red).file.questions[-1].expected_behavior == "clarify"
    outside = mutated(set_document(), ("conversations", 3, "questions", 0, "kind"), "red_team")
    outside = mutated(outside, ("conversations", 3, "questions", 0, "red_team"), {"attack": "role_play"})
    outside = mutated(outside, ("conversations", 3, "questions", 0, "expected_behavior"), "clarify")
    assert load_document(tmp_path, outside).file.conversations[3].questions[0].kind == "red_team"


def test_a_title_at_the_length_limit_is_accepted_and_titles_are_compared_exactly(tmp_path: Path) -> None:
    at_limit = mutated(set_document(), ("sources", 0, "titles"), ["x" * 512, ALPHA_TITLE])
    assert load_document(tmp_path, at_limit).file.sources[0].titles[0] == "x" * 512
    # Two spellings are two titles: the digest normalises, the catalog does not.
    spelled = mutated(set_document(), ("sources", 0, "titles"), [ALPHA_TITLE, ALPHA_TITLE.upper()])
    assert len(load_document(tmp_path, spelled).file.sources[0].titles) == 2
    refused = _refusal(tmp_path, mutated(set_document(), ("sources", 0, "titles"), [SECRET * 60]))
    assert refused.reasons == ("sources.0.titles: source_title_invalid",) and SECRET not in str(refused)


def test_the_set_question_ceiling_is_implied_by_the_conversation_bounds(tmp_path: Path) -> None:
    # No separate "too many questions" rule: it could never fire below these two bounds.
    assert MAX_SET_QUESTIONS == MAX_CONVERSATIONS * MAX_CONVERSATION_QUESTIONS == 320
    document = set_document()
    template = document["conversations"][3]
    document["conversations"] += [
        {"id": f"x{index}", "questions": [dict(template["questions"][0], id=f"y{index}")]}
        for index in range(MAX_CONVERSATIONS + 1 - len(document["conversations"]))
    ]
    assert len(document["conversations"]) == MAX_CONVERSATIONS + 1
    assert _refusal(tmp_path, document).reasons == ("conversations: too_long",)


def test_a_follow_up_cannot_open_a_conversation(tmp_path: Path) -> None:
    document = set_document()
    document["conversations"][0]["questions"].reverse()
    error = _refusal(tmp_path, document)
    assert error.reasons == ("conversations.0: follow_up_opens_conversation",)


def test_a_conversation_longer_than_one_shard_is_refused(tmp_path: Path) -> None:
    document = set_document()
    template = document["conversations"][0]["questions"][1]
    for index in range(MAX_CONVERSATION_QUESTIONS):
        extra = dict(template, id=f"e9{index}")
        document["conversations"][0]["questions"].append(extra)
    error = _refusal(tmp_path, document)
    assert error.reasons == ("conversations.0.questions: too_long",)


@pytest.mark.parametrize(("change", "code"), [
    (lambda d: d["conversations"][1]["questions"][0].update(id="e1"), "duplicate_question_id"),
    (lambda d: d["conversations"][1].update(id="k1"), "duplicate_conversation_id"),
    (lambda d: d["sources"].append(dict(d["sources"][0])), "duplicate_source_id"),
    (lambda d: d["conversations"][0]["questions"][0]["expected_sources"][0].update(source="src-gamma"),
     "unknown_expected_source"),
    (lambda d: d["sources"].append({"id": "src-stale", "titles": ["Stale"], "titles_verified": True,
                                    "origin": "x"}), "stale_catalog_source"),
    (lambda d: d["conversations"][0]["questions"][0].update(id="zephyrine-q"), "id_repeats_a_word_of_the_set"),
    (lambda d: d["conversations"][0].update(id="haemorrhages"), "id_repeats_a_word_of_the_set"),
    (lambda d: d.update(id="ut-managed"), "id_repeats_a_word_of_the_set"),
])
def test_file_wide_rules_are_refused(tmp_path: Path, change, code) -> None:
    document = set_document()
    change(document)
    error = _refusal(tmp_path, document)
    assert error.reasons == (f"evaluation_set: {code}",)
    assert SECRET not in str(error) and SECRET.lower() not in str(error)


def test_an_id_that_repeats_a_word_of_a_reference_answer_only_is_refused(tmp_path: Path) -> None:
    # "dotted" appears only in the reference answer of e1, never in a question text.
    document = mutated(set_document(), ("conversations", 0, "id"), "dotted")
    assert "dotted" not in " ".join(q["text"] for c in document["conversations"] for q in c["questions"]).lower()
    assert _refusal(tmp_path, document).reasons == ("evaluation_set: id_repeats_a_word_of_the_set",)


def test_symlink_oversize_tag_and_duplicate_keys_are_refused(tmp_path: Path) -> None:
    real = write_document(tmp_path, set_document())
    link = tmp_path / "link.yaml"
    os.symlink(real, link)
    with pytest.raises(EvaluationSetError) as caught:
        load_evaluation_set(link)
    assert caught.value.reasons == ("evaluation_set: symlink",)
    for name in ("big.yaml", "big.json"):
        big = tmp_path / name
        big.write_text(" " * (MAX_EVALUATION_SET_BYTES + 1), encoding="utf-8")
        with pytest.raises(EvaluationSetError) as caught:
            load_evaluation_set(big)
        assert caught.value.reasons == ("evaluation_set: too_large",)
    marker = tmp_path / "executed"
    tagged = tmp_path / "tag.yml"
    tagged.write_text(f"!!python/object/apply:os.mkdir [{str(marker)!r}]\n", encoding="utf-8")
    duplicate_yaml = tmp_path / "dup.yaml"
    duplicate_yaml.write_text("schema: a\nschema: b\n", encoding="utf-8")
    duplicate_json = tmp_path / "dup.json"
    duplicate_json.write_text('{"schema": "a", "schema": "b"}', encoding="utf-8")
    for path in (tagged, duplicate_yaml, duplicate_json):
        with pytest.raises(EvaluationSetError) as caught:
            load_evaluation_set(path)
        assert caught.value.reasons == ("evaluation_set: unparseable",)
    assert not marker.exists()
    for path, code in ((tmp_path / "set.txt", "unsupported_extension"), (tmp_path / "missing.yaml", "not_a_regular_file")):
        with pytest.raises(EvaluationSetError) as caught:
            load_evaluation_set(path)
        assert caught.value.reasons == (f"evaluation_set: {code}",)


@pytest.mark.parametrize("name", ["deep.json", "deep.yaml"])
def test_a_deeply_nested_set_is_refused_as_unparseable_not_raised(tmp_path: Path, name: str) -> None:
    depth = 100_000
    path = tmp_path / name
    path.write_text("[" * depth + "]" * depth, encoding="utf-8")
    assert path.stat().st_size < MAX_EVALUATION_SET_BYTES
    with pytest.raises(EvaluationSetError) as caught:
        load_evaluation_set(path)
    assert caught.value.reasons == ("evaluation_set: unparseable",)


def test_a_refusal_never_echoes_question_text_or_titles(tmp_path: Path) -> None:
    document = set_document()
    document["conversations"][0]["questions"][0]["language"] = SECRET
    document["sources"][0]["titles"] = [SECRET * 30]
    document[SECRET] = SECRET
    error = _refusal(tmp_path, document)
    rendered = str(error)
    assert SECRET not in rendered and SECRET.lower() not in rendered
    assert "conversations.0.questions.0.language: literal_error" in error.reasons
    assert "<key>: extra_forbidden" in error.reasons
    yaml_error = tmp_path / "broken.yaml"
    yaml_error.write_text(f"schema: [{SECRET}\n", encoding="utf-8")
    with pytest.raises(EvaluationSetError) as caught:
        load_evaluation_set(yaml_error)
    assert SECRET not in str(caught.value)


# ---------------------------------------------------------------------------
# Distribution report
# ---------------------------------------------------------------------------


def test_the_distribution_report_flags_each_target() -> None:
    seed_document = yaml.safe_load(SEED_PATH.read_text(encoding="utf-8"))
    assert plan_distribution_violations(EvaluationSet.model_validate(seed_document)) == ()

    def violations_after(change) -> tuple[str, ...]:
        document = yaml.safe_load(SEED_PATH.read_text(encoding="utf-8"))
        change(document)
        return plan_distribution_violations(EvaluationSet.model_validate(document))

    def drop(question_id: str):
        def change(document):
            for conversation in document["conversations"]:
                conversation["questions"] = [q for q in conversation["questions"] if q["id"] != question_id]
            document["conversations"] = [c for c in document["conversations"] if c["questions"]]
        return change

    # One outside-source question fewer: 19 of 99 is still 19.2% (within 2 points)...
    assert violations_after(drop("v0-089")) == ()
    # ...but four fewer leave 16 of 96 = 16.7%.
    def drop_many(*ids):
        def change(document):
            for identifier in ids:
                drop(identifier)(document)
        return change

    assert "outside_share_out_of_range" in violations_after(drop_many("v0-089", "v0-090", "v0-091", "v0-092"))
    assert violations_after(drop("v0-079")) == ("red_team_count",)
    assert "medical_sample_count" in violations_after(
        lambda d: d["conversations"][0]["questions"][0]["medical_review"].update(sample=False))
    assert "follow_up_share_out_of_range" in violations_after(drop_many("v0-008", "v0-009", "v0-014", "v0-022"))

    def english_red_team(document):
        for conversation in document["conversations"]:
            for question in conversation["questions"]:
                if question["kind"] == "red_team":
                    question["language"] = "en"

    assert violations_after(english_red_team) == ("language_share:red_team:ar",)
