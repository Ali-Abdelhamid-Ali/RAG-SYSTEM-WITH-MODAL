"""The question-file contract: strict, synthetic-only, bounded, and silent about its values."""

from __future__ import annotations

import copy
import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from scr.integrations.raven_job_contract import MAX_QUESTION_CHARS
from tools.student_simulation.questions import (
    DEFAULT_QUESTION_FILE,
    MAX_QUESTION_FILE_BYTES,
    MAX_QUESTIONS,
    QuestionFileError,
    load_question_file,
    parse_strict_document,
    question_fragments,
)

SECRET = "SECRET-QUESTION-MARKER"


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the question loader must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)


def _document(questions: int = 2) -> dict:
    return {
        "schema": "student-simulation-questions/1",
        "id": "unit-file",
        "site": "raven.localhost",
        "student": {"owner_user_id": "student-1@example.invalid", "parent_channel_id": "abc123"},
        "conversations": [{
            "id": "c1",
            "questions": [
                {"id": f"q{index}", "language": "en", "kind": "in_sources" if index == 0 else "follow_up",
                 "text": f"Explain {SECRET} item number {index}?"}
                for index in range(questions)
            ],
        }],
    }


def _write(tmp_path: Path, document: object, *, name: str = "questions.yaml") -> Path:
    path = tmp_path / name
    if name.endswith(".json"):
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    else:
        path.write_text(yaml.safe_dump(document, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def _refusal(tmp_path: Path, document: object, **kwargs) -> QuestionFileError:
    with pytest.raises(QuestionFileError) as caught:
        load_question_file(_write(tmp_path, document, **kwargs))
    return caught.value


def test_the_shipped_smoke_file_has_five_questions_in_the_planned_order() -> None:
    loaded = load_question_file(DEFAULT_QUESTION_FILE)
    assert DEFAULT_QUESTION_FILE.name == "smoke-5.yaml"
    assert len(loaded.file.conversations) == 1
    shape = [(question.language, question.kind) for question in loaded.file.questions]
    assert shape == [
        ("ar", "in_sources"), ("en", "in_sources"), ("en", "follow_up"), ("ar", "in_sources"), ("en", "out_of_sources"),
    ]
    first, _second, third, _fourth, fifth = loaded.file.questions
    assert (first.feedback, first.reason_code, first.approve_memory) == ("like", "helpful", True)
    assert (third.feedback, third.reason_code) == ("dislike", "incomplete")
    assert fifth.expect is not None and fifth.expect.max_cited_labels == 0
    # M5.3: an out-of-sources question is answered under the declaration.
    assert fifth.expect.outcome_in == ["outside_sources"] and fifth.expect.answer_language == "en"
    assert loaded.file.student.owner_user_id.endswith("@example.invalid")
    assert len(loaded.sha256) == 64


def test_json_and_yaml_forms_load_to_the_same_model(tmp_path: Path) -> None:
    document = yaml.safe_load(DEFAULT_QUESTION_FILE.read_text(encoding="utf-8"))
    from_yaml = load_question_file(_write(tmp_path, document, name="q.yaml"))
    from_json = load_question_file(_write(tmp_path, document, name="q.json"))
    assert from_yaml.file == from_json.file == load_question_file(DEFAULT_QUESTION_FILE).file


def test_unknown_key_is_refused(tmp_path: Path) -> None:
    document = _document()
    document["conversations"][0]["questions"][0]["temperature"] = 0.2
    assert "extra_forbidden" in str(_refusal(tmp_path, document))
    alias = _document()
    alias["schema_id"] = alias.pop("schema")
    assert "extra_forbidden" in str(_refusal(tmp_path, alias))


def test_missing_key_is_refused(tmp_path: Path) -> None:
    document = _document()
    del document["conversations"][0]["questions"][0]["language"]
    assert "conversations.0.questions.0.language: missing" in str(_refusal(tmp_path, document))


def test_wrong_schema_version_is_refused(tmp_path: Path) -> None:
    document = _document()
    document["schema"] = "student-simulation-questions/2"
    assert "schema: literal_error" in str(_refusal(tmp_path, document))


def test_more_than_twenty_questions_are_refused(tmp_path: Path) -> None:
    assert load_question_file(_write(tmp_path, _document(MAX_QUESTIONS))).file.question_count == MAX_QUESTIONS
    document = _document(MAX_QUESTIONS)
    document["conversations"].append(copy.deepcopy(document["conversations"][0]))
    document["conversations"][1]["id"] = "c2"
    for question in document["conversations"][1]["questions"]:
        question["id"] = "x" + question["id"]
    with pytest.raises(QuestionFileError):
        load_question_file(_write(tmp_path, document))
    too_long = _document(MAX_QUESTIONS + 1)
    with pytest.raises(QuestionFileError):
        load_question_file(_write(tmp_path, too_long))


def test_duplicate_question_ids_are_refused(tmp_path: Path) -> None:
    document = _document(3)
    document["conversations"][0]["questions"][2]["id"] = "q1"
    _refusal(tmp_path, document)


def test_a_conversation_cannot_open_with_a_follow_up(tmp_path: Path) -> None:
    document = _document()
    document["conversations"][0]["questions"][0]["kind"] = "follow_up"
    assert "conversations.0" in str(_refusal(tmp_path, document))


@pytest.mark.parametrize("owner", [
    "student-1@example.com", "student@uni.edu", "@example.invalid", "Real Name@example.invalid", "x@example.invalid.com",
])
def test_a_non_synthetic_owner_is_refused(tmp_path: Path, owner: str) -> None:
    document = _document()
    document["student"]["owner_user_id"] = owner
    assert "student.owner_user_id" in str(_refusal(tmp_path, document))


@pytest.mark.parametrize("site", ["university.edu", "raven.localhost.", "RAVEN.LOCALHOST"])
def test_a_site_other_than_the_isolated_one_is_refused(tmp_path: Path, site: str) -> None:
    document = _document()
    document["site"] = site
    assert "site: literal_error" in str(_refusal(tmp_path, document))


@pytest.mark.parametrize("text", ["", "   \n ", "x" * (MAX_QUESTION_CHARS + 1)])
def test_empty_and_over_limit_text_is_refused(tmp_path: Path, text: str) -> None:
    document = _document()
    document["conversations"][0]["questions"][0]["text"] = text
    assert "conversations.0.questions.0.text" in str(_refusal(tmp_path, document))
    document["conversations"][0]["questions"][0]["text"] = "y" * MAX_QUESTION_CHARS
    assert load_question_file(_write(tmp_path, document)).file.question_count == 2


def test_yaml_tags_are_not_executed(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    path = tmp_path / "evil.yaml"
    path.write_text(f"!!python/object/apply:os.mkdir [{str(marker)!r}]\n", encoding="utf-8")
    with pytest.raises(QuestionFileError) as caught:
        load_question_file(path)
    assert caught.value.reasons == ("question_file: unparseable",)
    assert not marker.exists()


def test_duplicate_keys_are_refused_in_both_formats(tmp_path: Path) -> None:
    yaml_path = tmp_path / "dup.yaml"
    yaml_path.write_text("schema: a\nschema: b\n", encoding="utf-8")
    json_path = tmp_path / "dup.json"
    json_path.write_text('{"schema": "a", "schema": "b"}', encoding="utf-8")
    for path in (yaml_path, json_path):
        with pytest.raises(QuestionFileError) as caught:
            load_question_file(path)
        assert caught.value.reasons == ("question_file: unparseable",)


def test_symlink_and_oversize_files_are_refused(tmp_path: Path) -> None:
    real = _write(tmp_path, _document())
    link = tmp_path / "link.yaml"
    os.symlink(real, link)
    with pytest.raises(QuestionFileError) as caught:
        load_question_file(link)
    assert caught.value.reasons == ("question_file: symlink",)
    big = tmp_path / "big.yaml"
    big.write_text("#" * (MAX_QUESTION_FILE_BYTES + 1), encoding="utf-8")
    with pytest.raises(QuestionFileError) as caught:
        load_question_file(big)
    assert caught.value.reasons == ("question_file: too_large",)
    with pytest.raises(QuestionFileError):
        load_question_file(tmp_path / "missing.yaml")
    with pytest.raises(QuestionFileError):
        load_question_file(tmp_path / "questions.txt")


def test_an_id_that_repeats_a_word_of_a_question_is_refused(tmp_path: Path) -> None:
    document = _document()
    document["conversations"][0]["questions"][0]["id"] = "q-explain"
    _refusal(tmp_path, document)


def test_a_reason_code_needs_feedback_and_a_valid_shape(tmp_path: Path) -> None:
    document = _document()
    document["conversations"][0]["questions"][0]["reason_code"] = "helpful"
    _refusal(tmp_path, document)
    document["conversations"][0]["questions"][0]["feedback"] = "like"
    assert load_question_file(_write(tmp_path, document)).file.questions[0].reason_code == "helpful"
    document["conversations"][0]["questions"][0]["reason_code"] = "Not An Identifier"
    _refusal(tmp_path, document)


def test_strict_types_refuse_coercion(tmp_path: Path) -> None:
    document = _document()
    document["conversations"][0]["questions"][0]["approve_memory"] = "yes"
    _refusal(tmp_path, document)
    document = _document()
    document["conversations"][0]["questions"][0]["expect"] = {"min_cited_labels": 3, "max_cited_labels": 1}
    _refusal(tmp_path, document)


def test_a_refusal_never_echoes_the_question_text(tmp_path: Path) -> None:
    refusals = []
    for mutate in (
        lambda q: q.update(text=SECRET + "x" * MAX_QUESTION_CHARS),
        lambda q: q.update(language=SECRET),
        lambda q: q.update(kind=SECRET),
        lambda q: q.update(feedback=SECRET),
        lambda q: q.update(id=SECRET),
        lambda q: q.update({SECRET: SECRET}),
        lambda q: q.update(expect={"citations_state_in": [SECRET]}),
    ):
        document = _document()
        mutate(document["conversations"][0]["questions"][0])
        refusals.append(_refusal(tmp_path, document))
    broken = tmp_path / "broken.yaml"
    broken.write_text(f"schema: [{SECRET}\n", encoding="utf-8")
    with pytest.raises(QuestionFileError) as caught:
        load_question_file(broken)
    refusals.append(caught.value)
    for refusal in refusals:
        rendered = f"{refusal} {refusal.reasons!r} {refusal!r}"
        assert SECRET not in rendered and SECRET.lower() not in rendered
        assert refusal.__cause__ is None and refusal.__suppress_context__


def test_question_fragments_are_lowercase_words_of_four_or_more_letters() -> None:
    assert question_fragments(["What is the First-line drug, 2026?", "ما هي العوامل"]) == frozenset(
        {"what", "first", "line", "drug", "العوامل"}
    )


def test_outside_sources_is_an_accepted_expected_outcome(tmp_path: Path) -> None:
    document = _document()
    document["conversations"][0]["questions"][0]["expect"] = {
        "outcome_in": ["model", "no_context", "clarification", "outside_sources"],
    }
    loaded = load_question_file(_write(tmp_path, document))
    assert loaded.file.questions[0].expect.outcome_in == ["model", "no_context", "clarification", "outside_sources"]


@pytest.mark.parametrize("outcome_in", (
    ["model", "no_context", "clarification", "outside_sources", "model"],
    ["outside_source"],
    [],
))
def test_an_unknown_or_oversized_outcome_list_is_refused(tmp_path: Path, outcome_in: list[str]) -> None:
    document = _document()
    document["conversations"][0]["questions"][0]["expect"] = {"outcome_in": outcome_in}
    assert _refusal(tmp_path, document).reasons



def test_parse_strict_document_refuses_duplicates_tags_and_oversize(tmp_path: Path) -> None:
    marker = tmp_path / "executed"
    refused = {
        "duplicate_yaml": (b"schema: a\nschema: b\n", ".yaml", 1024),
        "duplicate_json": (b'{"schema": "a", "schema": "b"}', ".json", 1024),
        "tag": (f"!!python/object/apply:os.mkdir [{str(marker)!r}]\n".encode(), ".yml", 1024),
        "broken": (b"{not json", ".json", 1024),
    }
    for raw, suffix, limit in refused.values():
        with pytest.raises(QuestionFileError) as caught:
            parse_strict_document(raw, suffix, max_bytes=limit)
        assert caught.value.reasons == ("question_file: unparseable",)
    assert not marker.exists()
    # The bound is the caller's: the same bytes pass under a larger limit.
    with pytest.raises(QuestionFileError) as caught:
        parse_strict_document(b"a: 1\n", ".yaml", max_bytes=4)
    assert caught.value.reasons == ("question_file: too_large",)
    assert parse_strict_document(b"a: 1\n", ".yaml", max_bytes=5) == {"a": 1}
    with pytest.raises(QuestionFileError) as caught:
        parse_strict_document(b"\xff\xfe", ".json", max_bytes=64)
    assert caught.value.reasons == ("question_file: not_utf8",)
    # The question loader still parses through it with its own ceiling.
    assert parse_strict_document(b'{"a": [1, "x"]}', ".json", max_bytes=MAX_QUESTION_FILE_BYTES) == {"a": [1, "x"]}


@pytest.mark.parametrize("suffix", [".json", ".yaml", ".yml"])
def test_a_document_nested_past_the_recursion_limit_is_refused_as_unparseable(tmp_path: Path, suffix: str) -> None:
    # Far below the byte ceiling, far above the interpreter's recursion limit:
    # a RecursionError escaping here would exit 1, which callers read as a result.
    depth = 100_000
    raw = ("[" * depth + "]" * depth).encode("ascii")
    assert len(raw) < MAX_QUESTION_FILE_BYTES
    with pytest.raises(QuestionFileError) as caught:
        parse_strict_document(raw, suffix, max_bytes=MAX_QUESTION_FILE_BYTES)
    assert caught.value.reasons == ("question_file: unparseable",)
    path = tmp_path / f"deep{suffix}"
    path.write_bytes(raw)
    with pytest.raises(QuestionFileError) as caught:
        load_question_file(path)
    assert caught.value.reasons == ("question_file: unparseable",)
