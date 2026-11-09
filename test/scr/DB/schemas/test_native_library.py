from __future__ import annotations

from uuid import uuid4

import pytest

from scr.DB.schemas.native_library import NativeAnswerDecision, NativeLibraryCourseSelection, NativeLibrarySelection


def test_native_library_selection_is_canonical_and_order_independent() -> None:
    chapter_a, chapter_b, private = "chapter:alpha", "academic/chapter:beta", uuid4()
    course = "course/" + "a" * 64
    first = NativeLibrarySelection.from_values(
        course_ref=course,
        chapter_refs=[chapter_b, chapter_a, chapter_a],
        private_resource_ids=[private],
    )
    replay = NativeLibrarySelection.from_values(
        course_ref=course,
        chapter_refs=[chapter_a, chapter_b],
        private_resource_ids=[private],
    )

    assert first.canonical_json == replay.canonical_json
    assert first.digest == replay.digest
    assert NativeLibrarySelection.from_canonical_json(first.canonical_json) == first


def test_native_library_selection_v2_is_bounded_canonical_and_preserves_v1_digest() -> None:
    first, second = "course/" + "a" * 64, "course/" + "b" * 64
    legacy = NativeLibrarySelection.from_values(course_ref=first)
    multi = NativeLibrarySelection.from_course_selections(course_selections=(
        NativeLibraryCourseSelection.from_values(course_ref=second, chapter_refs=["chapter:b"]),
        NativeLibraryCourseSelection.from_values(course_ref=first, chapter_refs=["chapter:a"]),
    ))
    assert legacy.canonical_json == '{"chapter_refs":[],"course_ref":"' + first + '","private_resource_ids":[]}'
    assert [entry.course_ref for entry in multi.course_entries] == [first, second]
    assert NativeLibrarySelection.from_canonical_json(multi.canonical_json) == multi
    assert len(multi.scope_digest) == 64
    single_v2 = NativeLibrarySelection.from_course_selections(course_selections=(
        NativeLibraryCourseSelection.from_values(course_ref=first),
    ))
    assert NativeLibrarySelection.from_canonical_json(single_v2.canonical_json) == single_v2
    with pytest.raises(ValueError, match="repeat|at least two"):
        NativeLibrarySelection.from_course_selections(course_selections=(
            NativeLibraryCourseSelection.from_values(course_ref=first),
            NativeLibraryCourseSelection.from_values(course_ref=first),
        ))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"course_ref": "course/not-a-canonical-reference"},
        {"course_ref": "course/" + "A" * 64},
        {"course_ref": "course/" + "a" * 64, "chapter_refs": ["bad\nchapter"]},
        {"course_ref": "course/" + "a" * 64, "private_resource_ids": [uuid4()] * 51},
    ],
    ids=["course-ref", "uppercase-hash", "chapter-alias", "selection-cap"],
)
def test_native_library_selection_rejects_noncanonical_values(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        NativeLibrarySelection.from_values(**kwargs)


def test_native_library_selection_rejects_noncanonical_json() -> None:
    course = "course/" + "a" * 64
    with pytest.raises(ValueError, match="invalid shape|canonical"):
        NativeLibrarySelection.from_canonical_json(
            '{"course_ref":"' + course + '","chapter_refs":[],"private_resource_ids":[]}'
        )


def test_native_library_selection_rejects_oversized_or_surrogate_aliases() -> None:
    course = "course/" + "a" * 64
    with pytest.raises(ValueError, match="snapshot limit"):
        NativeLibrarySelection.from_values(
            course_ref=course,
            chapter_refs=["ع" * 250 + str(index) for index in range(50)],
        )
    with pytest.raises(ValueError, match="catalog aliases"):
        NativeLibrarySelection.from_values(course_ref=course, chapter_refs=["chapter\ud800"])


def test_native_library_selection_snapshots_only_verified_image_metadata() -> None:
    from scr.integrations.raven_multimodal import NativeImageAttachmentReference

    image = NativeImageAttachmentReference(
        attachment_id="raven-image-a", source_message_id="question-a", source_revision=2,
        server_handle="private-file-a", media_type="image/png", byte_size=10,
        sha256="a" * 64,
    )
    selection = NativeLibrarySelection.from_values(
        course_ref="course/" + "a" * 64, images=[image],
    )
    assert "server_handle" in selection.canonical_json
    assert "content" not in selection.canonical_json
    assert NativeLibrarySelection.from_canonical_json(selection.canonical_json) == selection
    with pytest.raises(ValueError, match="must not repeat"):
        NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64, images=[image, image])
    # Up to MAX_QUESTION_IMAGES (4), in send order (2026-11-03); a fifth is refused.
    from dataclasses import replace
    several = [replace(image, attachment_id=f"img-{index}") for index in (3, 1, 2)]
    kept = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64, images=several)
    assert [item.attachment_id for item in kept.images] == ["img-3", "img-1", "img-2"]
    assert NativeLibrarySelection.from_canonical_json(kept.canonical_json) == kept
    with pytest.raises(ValueError, match="at most 4"):
        NativeLibrarySelection.from_values(
            course_ref="course/" + "a" * 64,
            images=[replace(image, attachment_id=f"img-{index}") for index in range(5)],
        )


def test_native_answer_decision_is_canonical_and_bounded() -> None:
    decision = NativeAnswerDecision(
        outcome="model", finish_reason="length", citation_status="unknown_stripped",
        valid_citation_count=1, unknown_citation_count=2, source_count=3, threshold_status="evaluated",
        post_processing_status="reranker_fallback_neighbors",
        query_status="deterministic_baseline", fallback_status="reranker_fallback",
        prompt_version="raven-native-library-answer-v1",
    )

    assert NativeAnswerDecision.from_canonical_json(decision.canonical_json) == decision
    with pytest.raises(ValueError, match="invalid shape|canonical"):
        NativeAnswerDecision.from_canonical_json(
            '{"outcome":"model","finish_reason":"length","citation_status":"unknown_stripped",'
            '"valid_citation_count":1,"unknown_citation_count":2,"source_count":3,"threshold_status":"evaluated",'
            '"post_processing_status":"reranker_fallback_neighbors","query_status":"deterministic_baseline",'
            '"fallback_status":"reranker_fallback","prompt_version":"raven-native-library-answer-v1"}'
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"outcome": "no_context", "finish_reason": "stop", "citation_status": "not_applicable", "valid_citation_count": 0, "unknown_citation_count": 0, "source_count": 0, "threshold_status": "not_applicable", "post_processing_status": "not_applicable", "query_status": "not_applicable", "fallback_status": "no_context", "prompt_version": "raven-native-library-answer-v1"},
        {"outcome": "model", "finish_reason": "stop", "citation_status": "valid", "valid_citation_count": 1, "unknown_citation_count": 21, "source_count": 1, "threshold_status": "configured", "post_processing_status": "vector_baseline", "query_status": "deterministic_baseline", "fallback_status": "none", "prompt_version": "raven-native-library-answer-v1"},
        {"outcome": "model", "finish_reason": "stop", "citation_status": "valid", "valid_citation_count": 1, "unknown_citation_count": 0, "source_count": 1, "threshold_status": "configured", "post_processing_status": "vector_baseline", "query_status": "deterministic_baseline", "fallback_status": "rerank_failed", "prompt_version": "raven-native-library-answer-v1"},
        {"outcome": "model", "finish_reason": "stop", "citation_status": "valid", "valid_citation_count": 0, "unknown_citation_count": 0, "source_count": 1, "threshold_status": "configured", "post_processing_status": "vector_baseline", "query_status": "deterministic_baseline", "fallback_status": "none", "prompt_version": "raven-native-library-answer-v1"},
        {"outcome": "model", "finish_reason": "stop", "citation_status": "unknown_stripped_overflow", "valid_citation_count": 0, "unknown_citation_count": 2, "source_count": 1, "threshold_status": "configured", "post_processing_status": "vector_baseline", "query_status": "deterministic_baseline", "fallback_status": "none", "prompt_version": "raven-native-library-answer-v1"},
    ],
    ids=["no-context-provider-finish", "count-cap", "unknown-fallback", "valid-without-reference", "overflow-not-capped"],
)
def test_native_answer_decision_rejects_nonterminal_or_unbounded_values(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        NativeAnswerDecision(**kwargs)


def test_clarification_decision_roundtrips_without_changing_legacy_outcomes():
    from dataclasses import replace
    from scr.integrations.raven_job_service import _native_answer_decision
    from scr.DB.schemas.native_library import NativeAnswerDecision
    for outcome in ['no_context','clarification']:
        decision=_native_answer_decision(outcome=outcome,prompt_version='raven-native-library-answer-v1',library_context=None,citation_valid_count=0,citation_unknown_count=0,finish_reason=None)
        assert NativeAnswerDecision.from_canonical_json(decision.canonical_json) == decision
        with pytest.raises(ValueError):replace(decision,finish_reason='stop')


def test_visual_observation_decision_is_versioned_and_legacy_json_stays_exact() -> None:
    visual = NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0,
        threshold_status="not_configured", post_processing_status="vector_baseline",
        query_status="deterministic_baseline", fallback_status="none",
        prompt_version="raven-native-image-observation-v1",
        observation_kind="visual_observation",
    )
    assert NativeAnswerDecision.from_canonical_json(visual.canonical_json) == visual
    assert '"observation_kind":"visual_observation"' in visual.canonical_json

    legacy = NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0,
        threshold_status="not_configured", post_processing_status="vector_baseline",
        query_status="deterministic_baseline", fallback_status="none",
        prompt_version="raven-native-image-observation-v1",
    )
    assert "observation_kind" not in legacy.canonical_json
    assert NativeAnswerDecision.from_canonical_json(legacy.canonical_json) == legacy


@pytest.mark.parametrize("override", [
    {"outcome": "clarification"},
    {"citation_status": "valid", "source_count": 1, "valid_citation_count": 1},
    {"prompt_version": "raven-native-library-answer-v1"},
])
def test_visual_observation_decision_rejects_forged_context(override: dict) -> None:
    values = dict(
        outcome="model", finish_reason="stop", citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0,
        threshold_status="not_configured", post_processing_status="vector_baseline",
        query_status="deterministic_baseline", fallback_status="none",
        prompt_version="raven-native-image-observation-v1",
        observation_kind="visual_observation",
    )
    values.update(override)
    with pytest.raises(ValueError, match="visual observation|no-context"):
        NativeAnswerDecision(**values)


# M13 T19: v6 changes only the source header; every v5 rule holds under it,
# and v5 rows stored before it keep validating.
_OUTSIDE_SOURCES_VERSIONS = (
    "raven-native-library-answer-v5", "raven-native-library-answer-v6", "raven-native-library-answer-v7", "raven-native-library-answer-v8",
    "raven-native-library-answer-v9", "raven-native-library-answer-v10", "raven-native-library-answer-v11",
    "raven-native-library-answer-v12",
)
_OUTSIDE_SOURCES_BASE = dict(
    outcome="outside_sources", finish_reason="stop", citation_status="missing",
    valid_citation_count=0, unknown_citation_count=0, source_count=2,
    threshold_status="configured", post_processing_status="reranked", query_status="deterministic_baseline",
    fallback_status="none", prompt_version="raven-native-library-answer-v5",
    cited_sentence_count=0, answer_sentence_count=3, sentence_count_overflow=False,
)


@pytest.mark.parametrize("override", [
    {},
    {"citation_status": "unknown_stripped", "unknown_citation_count": 2, "fallback_status": "reranker_fallback"},
    {"citation_status": "unknown_stripped_overflow", "unknown_citation_count": 20, "finish_reason": "length"},
    {"citation_status": "not_applicable", "source_count": 0, "fallback_status": "no_context",
     "threshold_status": "not_configured", "post_processing_status": "vector_baseline"},
])
@pytest.mark.parametrize("prompt_version", _OUTSIDE_SOURCES_VERSIONS)
def test_outside_sources_decision_round_trips_canonically(override: dict, prompt_version: str) -> None:
    decision = NativeAnswerDecision(**(_OUTSIDE_SOURCES_BASE | {"prompt_version": prompt_version} | override))

    assert NativeAnswerDecision.from_canonical_json(decision.canonical_json) == decision
    assert '"outcome":"outside_sources"' in decision.canonical_json
    assert "observation_kind" not in decision.canonical_json


@pytest.mark.parametrize("override", [
    {"finish_reason": None},
    {"valid_citation_count": 1},
    {"cited_sentence_count": 1},
    {"fallback_status": "clarification"},
    {"observation_kind": "visual_observation"},
    {"prompt_version": "raven-native-library-answer-v4"},
    {"source_count": 0, "citation_status": "not_applicable"},
    {"fallback_status": "no_context"},
    {"citation_status": "valid"},
    {"citation_status": "not_applicable"},
    {"citation_status": "missing", "unknown_citation_count": 1},
    {"citation_status": "unknown_stripped", "unknown_citation_count": 0},
    {"citation_status": "unknown_stripped_overflow", "unknown_citation_count": 5},
    {"source_count": 0, "citation_status": "missing", "fallback_status": "no_context"},
    {"source_count": 0, "citation_status": "not_applicable", "fallback_status": "no_context", "unknown_citation_count": 1},
])
@pytest.mark.parametrize("prompt_version", _OUTSIDE_SOURCES_VERSIONS)
def test_outside_sources_decision_rejects_every_broken_invariant(override: dict, prompt_version: str) -> None:
    with pytest.raises(ValueError):
        NativeAnswerDecision(**(_OUTSIDE_SOURCES_BASE | {"prompt_version": prompt_version} | override))


_V5_MODEL_BASE = dict(
    outcome="model", finish_reason="stop", citation_status="valid",
    valid_citation_count=1, unknown_citation_count=0, source_count=2,
    threshold_status="configured", post_processing_status="reranked", query_status="deterministic_baseline",
    fallback_status="none", prompt_version="raven-native-library-answer-v5",
    cited_sentence_count=1, answer_sentence_count=2, sentence_count_overflow=False,
)


@pytest.mark.parametrize("override", [
    {},
    # A valid citation survives beside stripped unknown labels.
    {"citation_status": "unknown_stripped", "unknown_citation_count": 1},
    # Older contracts keep their old meaning for rows already stored.
    {"prompt_version": "raven-native-library-answer-v4", "citation_status": "missing",
     "valid_citation_count": 0, "cited_sentence_count": 0},
])
@pytest.mark.parametrize("prompt_version", _OUTSIDE_SOURCES_VERSIONS)
def test_a_v5_or_v6_model_decision_is_accepted_only_with_a_displayed_citation(override: dict, prompt_version: str) -> None:
    decision = NativeAnswerDecision(**(_V5_MODEL_BASE | {"prompt_version": prompt_version} | override))

    assert NativeAnswerDecision.from_canonical_json(decision.canonical_json) == decision


@pytest.mark.parametrize("override", [
    # Sources sent, none cited: that answer is ``outside_sources`` under v5.
    {"citation_status": "missing", "valid_citation_count": 0, "cited_sentence_count": 0},
    {"citation_status": "unknown_stripped", "unknown_citation_count": 2, "valid_citation_count": 0,
     "cited_sentence_count": 0},
    {"citation_status": "unknown_stripped_overflow", "unknown_citation_count": 20, "valid_citation_count": 0,
     "cited_sentence_count": 0},
    # No source sent: the v5 general prompt, also ``outside_sources``.
    {"citation_status": "not_applicable", "source_count": 0, "valid_citation_count": 0,
     "cited_sentence_count": 0},
])
@pytest.mark.parametrize("prompt_version", _OUTSIDE_SOURCES_VERSIONS)
def test_an_uncited_v5_or_v6_library_answer_cannot_be_stored_as_model(override: dict, prompt_version: str) -> None:
    """M5.3: the worker's rule is repeated in the decision (mutation-checked).

    M13 T19: the same rule binds v6.
    """
    with pytest.raises(ValueError, match=r"uncited v5\+ library answer must be outside_sources"):
        NativeAnswerDecision(**(_V5_MODEL_BASE | {"prompt_version": prompt_version} | override))


def test_the_current_prompt_version_is_one_the_decision_accepts() -> None:
    """The serving prompt version (v6, M13 T19) is a stored, v5-ruled version."""
    from scr.DB.schemas.native_library import _OUTSIDE_SOURCES_PROMPT_VERSIONS, _PROMPT_VERSIONS
    from scr.stores.library.retrieval_context import SOURCE_GROUNDED_PROMPT_VERSION

    assert SOURCE_GROUNDED_PROMPT_VERSION == "raven-native-library-answer-v12"
    assert SOURCE_GROUNDED_PROMPT_VERSION in _PROMPT_VERSIONS
    assert _OUTSIDE_SOURCES_PROMPT_VERSIONS == frozenset((*_OUTSIDE_SOURCES_VERSIONS, "raven-native-image-educational-mixed-v1", "raven-native-image-interpretation-mixed-v3",
        "raven-native-image-interpretation-mixed-v4", "raven-native-image-interpretation-mixed-v5"))
    assert _OUTSIDE_SOURCES_PROMPT_VERSIONS <= _PROMPT_VERSIONS


def test_outside_sources_declarations_are_stripped_from_the_start_only() -> None:
    from scr.DB.schemas.native_library import (
        OUTSIDE_SOURCES_DECLARATIONS,
        outside_sources_declared,
        strip_outside_sources_declarations,
    )

    english, arabic = OUTSIDE_SOURCES_DECLARATIONS["en"], OUTSIDE_SOURCES_DECLARATIONS["ar"]
    # Unchanged, byte for byte, when no declaration opens the text.
    for text in ("  Answer [S1].\n", "Answer. " + english, ""):
        assert strip_outside_sources_declarations(text) == text
    assert strip_outside_sources_declarations(english + "\n\nAnswer.") == "Answer."
    assert strip_outside_sources_declarations(" " + arabic + "\n" + english + " Answer.") == "Answer."
    assert strip_outside_sources_declarations(english) == ""
    with pytest.raises(ValueError):
        strip_outside_sources_declarations(None)  # type: ignore[arg-type]

    assert outside_sources_declared(english + "\n\nAnswer.")
    assert outside_sources_declared(arabic + "\n\nإجابة.")
    for content in (
        "Answer.", english + "Answer.", english + "\nAnswer.", english + "\n\n  ", " " + english + "\n\nAnswer.",
        english + "\n\n" + arabic + "\n\nAnswer.", english[:-1] + "\n\nAnswer.", None,
    ):
        assert not outside_sources_declared(content)  # type: ignore[arg-type]


@pytest.mark.parametrize("invisible", ("\u200b", "\u200c", "\u200d", "\u2060", "\ufeff", " \u200b\n\ufeff "))
def test_a_declaration_behind_invisible_characters_is_still_a_leading_copy(invisible: str) -> None:
    """Zero-width characters and the BOM are not whitespace to ``str.strip``; they must not hide a copy."""
    from scr.DB.schemas.native_library import (
        OUTSIDE_SOURCES_DECLARATIONS,
        outside_sources_declared,
        strip_outside_sources_declarations,
    )

    english, arabic = OUTSIDE_SOURCES_DECLARATIONS["en"], OUTSIDE_SOURCES_DECLARATIONS["ar"]
    assert strip_outside_sources_declarations(invisible + english + "\n\nAnswer.") == "Answer."
    assert strip_outside_sources_declarations(english + invisible + arabic + invisible + "Answer.") == "Answer."
    assert strip_outside_sources_declarations(english + invisible) == ""
    # Text that opens with no declaration is still returned byte for byte.
    assert strip_outside_sources_declarations(invisible + "Answer.") == invisible + "Answer."
    # The persistence guard refuses a second, hidden copy after the declaration.
    assert not outside_sources_declared(english + "\n\n" + invisible + arabic + "\n\nAnswer.")


# ---------------------------------------------------------------------------
# M13 T20: books by id, and the cited-sources block
# ---------------------------------------------------------------------------


def test_books_by_id_are_a_v2_field_that_leaves_older_snapshots_byte_identical() -> None:
    import json

    course = "lms-course/" + "a" * 64
    book_a, book_b = sorted((str(uuid4()), str(uuid4())))
    plain = NativeLibraryCourseSelection.from_values(course_ref=course, chapter_refs=["chapter:x"])
    assert "public_resource_ids" not in plain.canonical_payload
    books = NativeLibraryCourseSelection.from_values(course_ref=course, public_resource_ids=[book_b, book_a, book_a])
    assert books.public_resource_ids == (book_a, book_b) and books.item_count == 2
    selection = NativeLibrarySelection.from_course_selections(course_selections=[books])
    assert json.loads(selection.canonical_json)["courses"][0]["public_resource_ids"] == [book_a, book_b]
    assert NativeLibrarySelection.from_canonical_json(selection.canonical_json) == selection
    assert selection.public_resource_ids == (book_a, book_b)
    # A different book set is a different material scope.
    other = NativeLibrarySelection.from_course_selections(
        course_selections=[NativeLibraryCourseSelection.from_values(course_ref=course, public_resource_ids=[book_a])],
    )
    assert other.scope_digest != selection.scope_digest
    # An explicitly empty list is not canonical (the key is omitted instead).
    stored = json.loads(selection.canonical_json)
    stored["courses"][0]["public_resource_ids"] = []
    with pytest.raises(ValueError):
        NativeLibrarySelection.from_canonical_json(json.dumps(stored, separators=(",", ":"), sort_keys=True))


def test_books_count_toward_the_fifty_item_bound_and_never_overlap_private_ids() -> None:
    course = "course/" + "a" * 64
    shared = uuid4()
    with pytest.raises(ValueError, match="both private and public"):
        NativeLibraryCourseSelection.from_values(course_ref=course, private_resource_ids=[shared], public_resource_ids=[shared])
    with pytest.raises(ValueError, match="UUIDs"):
        NativeLibraryCourseSelection.from_values(course_ref=course, public_resource_ids=["book-1"])
    many = [NativeLibraryCourseSelection.from_values(
        course_ref="course/" + str(index) * 64, public_resource_ids=[uuid4() for _ in range(10)],
        chapter_refs=["chapter:x"] if index == 0 else [],
    ) for index in range(5)]
    with pytest.raises(ValueError, match="at most 50 source entries"):
        NativeLibrarySelection.from_course_selections(course_selections=many)


def test_the_cited_sources_block_is_removed_only_in_its_exact_closing_shape() -> None:
    from scr.DB.schemas.native_library import (
        CITED_SOURCES_HEADER,
        append_cited_sources_block,
        outside_sources_declared,
        strip_cited_sources_block,
        OUTSIDE_SOURCES_DECLARATIONS,
    )

    body = "Loop diuretics act on the loop of Henle [S1]."
    block = "\n\n" + CITED_SOURCES_HEADER + "\n[S1] 📕 Atlas — ص 4"
    assert append_cited_sources_block(body, ("[S1] 📕 Atlas — ص 4",)) == body + block
    assert append_cited_sources_block(body, ()) == body
    assert strip_cited_sources_block(body + block) == body
    # Two copies (a model copy, then the server's) both go.
    assert strip_cited_sources_block(body + block + block) == body
    # Not the exact shape: unchanged, byte for byte.
    for text in (
        body,
        body + "\n\n" + CITED_SOURCES_HEADER + "\nnot a source line",
        body + block + "\nand more text after it",
        body + "\n" + CITED_SOURCES_HEADER + "\n[S1] 📕 Atlas",
    ):
        assert strip_cited_sources_block(text) == text
    human = append_cited_sources_block(body, ("📕 Atlas without a label",))
    assert strip_cited_sources_block(human) == body
    with pytest.raises(ValueError):
        append_cited_sources_block(body, ("not a server source line",))
    # An answer declared outside the sources never carries the block.
    declared = OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\n" + body
    assert outside_sources_declared(declared)
    assert not outside_sources_declared(declared + block)

@pytest.mark.parametrize('kind', ['image_interpretation','clarification'])
def test_v3_backend_decision_preserves_raw_kind_without_extending_bridge(kind):
    from scr.integrations.raven_metadata_service import _public_terminal_answer_metadata
    values = dict(_OUTSIDE_SOURCES_BASE, prompt_version='raven-native-image-interpretation-v3',
        outcome='model', citation_status='not_applicable', source_count=0, response_kind=kind)
    decision = NativeAnswerDecision(**values)
    assert NativeAnswerDecision.from_canonical_json(decision.canonical_json) == decision
    assert 'response_kind' not in _public_terminal_answer_metadata(decision)
    assert 'service_grounding_outcome' not in _public_terminal_answer_metadata(decision)
    with pytest.raises(ValueError):
        NativeAnswerDecision(**(values | {'prompt_version':'raven-native-image-educational-v2'}))


def test_v3_raw_answer_requires_citations_except_explicit_service_grounding_rejection():
    values = dict(_OUTSIDE_SOURCES_BASE, prompt_version='raven-native-image-interpretation-mixed-v3',
        response_kind='answer', service_grounding_outcome='material_rejected')
    decision = NativeAnswerDecision(**values)
    assert decision.response_kind == 'answer' and decision.outcome == 'outside_sources'
    assert NativeAnswerDecision.from_canonical_json(decision.canonical_json) == decision
    for mutation in [{'service_grounding_outcome':None}, {'source_count':0},
                     {'response_kind':'image_interpretation'}, {'valid_citation_count':1},
                     {'prompt_version':'raven-native-image-educational-mixed-v1'}]:
        with pytest.raises(ValueError):
            NativeAnswerDecision(**(values | mutation))
