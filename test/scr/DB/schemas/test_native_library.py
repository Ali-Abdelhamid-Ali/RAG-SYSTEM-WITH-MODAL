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
    with pytest.raises(ValueError, match="at most 1"):
        NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64, images=[image, image])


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
