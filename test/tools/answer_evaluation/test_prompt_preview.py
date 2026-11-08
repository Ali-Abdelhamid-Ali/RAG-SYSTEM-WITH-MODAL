"""The offline prompt preview (M13 F2) and the v6-against-v7 citation set.

The preview renders the real prompt builder over synthetic LMS fixture
sources; nothing here reaches a model, a network, a database or a process.
"""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import pytest

from test.tools.answer_evaluation._support import STUDENT
from tools.answer_evaluation.evalset import load_evaluation_set
from tools.answer_evaluation.export import write_shards
from tools.answer_evaluation.prompt_preview import (
    DEFAULT_FIXTURE,
    EXIT_DOES_NOT_FIT,
    EXIT_OK,
    EXIT_REFUSED,
    FixtureRefused,
    load_fixture,
    render_question,
    run,
)
from tools.answer_evaluation.export import SHARD_MAX_QUESTIONS
from tools.student_simulation.questions import load_question_file

CITATION_SET = Path(__file__).resolve().parents[3] / "tools" / "answer_evaluation" / "sets" / "citation-v7.seed.yaml"


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the prompt preview must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)


def _preview(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    return run(list(argv), out), out.getvalue()


def test_every_fixture_prompt_fits_the_serving_floor_and_shows_every_label() -> None:
    code, output = _preview()
    assert code == EXIT_OK
    lines = output.splitlines()
    assert lines[0].startswith("prompt_version=raven-native-library-answer-v11 contract_sha256=a541cff67e3ba708d15983cf6037c05336159b4701db58921633994da6d2504f")
    rows = [line for line in lines if line.startswith("f2-")]
    assert len(rows) == len(load_fixture(DEFAULT_FIXTURE).questions) == 6
    for row in rows:
        assert "all_visible=true" in row, row
        fields = dict(part.split("=", 1) for part in row.split()[2:])
        assert int(fields["headroom"]) > 0, row


def test_the_preview_counts_what_the_builder_renders() -> None:
    fixture = load_fixture(DEFAULT_FIXTURE)
    rendered = render_question(
        fixture.questions[0], fixture_id=fixture.id, max_total_tokens=4_096, max_answer_tokens=512, has_image=False,
    )
    system, user = rendered.messages[0][1], rendered.messages[-1][1]
    assert rendered.system_bytes == len(system.encode("utf-8"))
    assert rendered.user_bytes == len(user.encode("utf-8"))
    assert rendered.visible_labels == ("S1", "S2", "S3") and rendered.every_label_visible
    # The fixture's 1-based pages reach the header unchanged (stored 0-based).
    assert '[S2] book "rag-lms-fixture-glaucoma-lecture.pdf"' in user and "pages 2\n" in user
    assert rendered.headroom == 4_096 - 512 - rendered.envelope_tokens


def test_show_prints_the_messages_and_image_selects_the_image_instructions() -> None:
    code, output = _preview("--show", "f2-05", "--image")
    assert code == EXIT_OK
    assert "image=true" in output
    assert "----- system -----" in output and "----- user -----" in output
    assert "prompt_version=raven-native-image-interpretation-mixed-v3" in output
    assert "preview_profile=rc2-image-interpretation-source-v3" in output
    assert "Provide an educational image interpretation and possible diagnosis" in output
    assert "Educational interpretation of the image" in output
    assert "What the selected material supports" in output
    assert "describe only what the image shows" not in output
    assert "How is diabetic retinopathy graded?" in output


def test_a_small_window_still_renders_every_source_whole() -> None:
    """No trimming (owner, 2026-11-02): a byte estimate over the window shows
    as negative headroom; it never drops a source."""
    code, output = _preview("--max-total-tokens", "1100", "--max-answer-tokens", "64")
    assert code == EXIT_OK
    rows = [line for line in output.splitlines() if line.startswith("f2-")]
    assert rows and all("all_visible=true" in row for row in rows)
    assert any(int(dict(part.split("=", 1) for part in row.split()[2:])["headroom"]) < 0 for row in rows)


def test_an_invalid_budget_is_reported_not_raised() -> None:
    code, output = _preview("--max-total-tokens", "1100", "--max-answer-tokens", "1100")
    assert code == EXIT_DOES_NOT_FIT
    assert "DOES_NOT_FIT" in output


@pytest.mark.parametrize(("mutate", "reason"), [
    (lambda doc: doc.update(extra=1), "fixture_invalid"),
    (lambda doc: doc["questions"].append(dict(doc["questions"][0])), "duplicate_question_id"),
    (lambda doc: doc["questions"][0]["sources"][0].update(component="lecture"), "fixture_invalid"),
    (lambda doc: doc.update(schema="citation-prompt-fixture/2"), "fixture_invalid"),
])
def test_a_malformed_fixture_is_refused(tmp_path: Path, mutate, reason: str) -> None:
    document = json.loads(DEFAULT_FIXTURE.read_text(encoding="utf-8"))
    mutate(document)
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(FixtureRefused, match=reason):
        load_fixture(path)
    code, output = _preview("--fixture", str(path))
    assert code == EXIT_REFUSED and output.startswith("REFUSED " + reason)


def test_duplicate_keys_symlinks_and_oversize_fixtures_are_refused(tmp_path: Path) -> None:
    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text('{"schema": "citation-prompt-fixture/1", "schema": "x"}', encoding="utf-8")
    with pytest.raises(FixtureRefused, match="duplicate_key"):
        load_fixture(duplicate)
    link = tmp_path / "link.json"
    link.symlink_to(DEFAULT_FIXTURE)
    with pytest.raises(FixtureRefused, match="fixture_not_a_regular_file"):
        load_fixture(link)
    large = tmp_path / "large.json"
    large.write_bytes(b" " * (256 * 1024 + 1))
    with pytest.raises(FixtureRefused, match="fixture_too_large"):
        load_fixture(large)


def test_the_citation_set_loads_and_exports_two_admissible_shards(tmp_path: Path) -> None:
    loaded = load_evaluation_set(CITATION_SET)
    questions = loaded.file.questions
    assert len(questions) == 10
    assert sum(question.kind == "in_source" for question in questions) == 7
    assert {question.language for question in questions if question.kind == "outside_source"} == {"ar", "en"}
    result = write_shards(loaded, student_source=STUDENT,
                          out_dir=".cache/student-simulation/answer-evaluation/citation-v7", repo_root=tmp_path)
    assert len(result.shards) == 2
    for path in result.shard_paths:
        assert load_question_file(path).file.question_count <= SHARD_MAX_QUESTIONS


def test_the_preview_says_its_headroom_excludes_the_worker_additions() -> None:
    """Review fix: the preview renders the source prompt only, so its headroom is an upper bound."""
    import tools.answer_evaluation.prompt_preview as module

    code, output = _preview()
    assert code == EXIT_OK
    assert output.splitlines()[1].endswith(" scope=source_prompt_only headroom=upper_bound")
    doc = " ".join(module.__doc__.split())
    assert "without the worker's additional system instructions" in doc
    assert "upper bound on the real headroom" in doc
    assert "exact source-grounded prompt the worker would send" not in doc
