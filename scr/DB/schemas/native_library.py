"""Trusted native-Raven library-selection snapshots.

The HTTP adapter constructs this only after resolving the current server-side
LibraryActor and its grants.  The job ledger stores its canonical JSON and
digest so a queued answer can never be redirected by later browser state.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import re
from types import MappingProxyType
from typing import Mapping
from uuid import UUID

from scr.DB.validation import VALID_ANSWER_FALLBACK_STATUSES, VALID_ANSWER_FINISH_REASONS, VALID_ANSWER_OUTCOMES
from scr.integrations.raven_multimodal import NativeImageAttachmentReference
from scr.shared.lms_access import LMS_ACCESS_CONTRACT, LmsSourceLessons, lms_groups_payload, parse_lms_groups
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.shared.answer_quality import remove_presentation_marks, truncate_loop


# A programme course key (``canonical_course_ref``) or, since M13 T15, an LMS
# course key (``canonical_lms_course_ref``, decision ق-W): LMS content is
# indexed once under its LMS course, so a student's whole-course choice must
# be able to name it.  Both shapes are opaque SHA-256 keys and cannot collide
# (``scr/stores/library/contracts.py`` ``is_lms_course_ref``).  The bridge's
# request contract still accepts ``course/`` only; ``lms-course/`` keys reach a
# selection solely through the server-side choice rebuilt at acceptance.
_COURSE_REF = re.compile(r"^(?:lms-)?course/[0-9a-f]{64}$")
_MAX_SELECTION_ITEMS = 50
_MAX_SELECTION_COURSES = 8
# Up to ``MAX_QUESTION_IMAGES`` verified images per question (2026-11-03).
_MAX_IMAGE_REFERENCES = MAX_QUESTION_IMAGES
# Declared once in ``scr/DB/validation.py`` (P4, 2026-10-06).
_ANSWER_OUTCOMES = VALID_ANSWER_OUTCOMES
_CITATION_STATUSES = frozenset({"valid", "missing", "unknown_stripped", "unknown_stripped_overflow", "not_applicable"})
_THRESHOLD_STATUSES = frozenset({"not_configured", "configured", "evaluated", "not_applicable"})
_POST_PROCESSING_STATUSES = frozenset({
    "vector_baseline", "reranked", "reranker_fallback", "vector_neighbors", "reranker_fallback_neighbors",
    "neighbor_fallback", "reranked_neighbor_fallback", "reranker_fallback_neighbor_fallback", "not_applicable",
})
_QUERY_STATUSES = frozenset({"deterministic_baseline", "rewrite_used", "rewrite_unavailable_fallback", "rewrite_fallback", "not_applicable"})
_FALLBACK_STATUSES = VALID_ANSWER_FALLBACK_STATUSES
#: Why an answer was regenerated once; mirrors ``scr.shared.answer_quality.DegenerateReason``
#: (platform), pinned by a test.
REGENERATION_REASONS = frozenset({"empty", "repetitive", "echo", "incomplete", "foreign_script", "template_echo"})
#: Whether the cited sentences were scored against their sources (plan
#: 2026-11-08 A6, record only): ``off`` (enabled, nothing cited), ``scored``,
#: ``unavailable`` (the scorer failed or timed out).  Absent when disabled.
CITATION_SUPPORT_STATUSES = frozenset({"off", "scored", "unavailable"})
#: How an Arabic question's English draft ended (plan 2026-11-08 A8, off by
#: default); mirrors ``raven_answer_pivot.PivotStatus``, pinned by a test.
PIVOT_STATUSES = frozenset({"translated", "rejected", "failed"})
#: The optional decision fields that may accompany any decision shape.
_OPTIONAL_DECISION_FIELDS = frozenset({
    "regeneration_reason", "answer_incomplete", "summary_due",
    "citation_support_status", "citation_supported_count", "citation_low_support_count", "pivot_status",
})
_IMAGE_V3_PROMPT_VERSIONS = frozenset({"raven-native-image-interpretation-v3", "raven-native-image-interpretation-mixed-v3"})
_PROMPT_VERSIONS = frozenset({
    "raven-native-answer-v1", "raven-native-answer-v2", "raven-native-library-answer-v1", "raven-native-library-answer-v2",
    "raven-native-library-answer-v3", "raven-native-library-answer-v4", "raven-native-library-answer-v5",
    "raven-native-library-answer-v6", "raven-native-library-answer-v7", "raven-native-library-answer-v8",
    "raven-native-library-answer-v9", "raven-native-library-answer-v10", "raven-native-chat-v10",
    # The turn-analysis routes (2026-11-05, plan C1).
    "raven-native-social-v1", "raven-native-clarify-v1",
    # Plan 2026-11-08 (track A): the language rule moved into the user turn
    # (A5) and the whole-course outline answer (A7).
    "raven-native-library-answer-v11", "raven-native-answer-v3", "raven-native-social-v2", "raven-native-clarify-v2",
    "raven-native-course-outline-v1",
    # Student-modes plan 2026-11-09: no refusal, no fixed notice.
    "raven-native-library-answer-v12", "raven-native-answer-v4", "raven-native-image-v6",
    "raven-native-image-interpretation-v3", "raven-native-image-interpretation-mixed-v3",
    "raven-native-image-interpretation-v4", "raven-native-image-interpretation-mixed-v4",
    "raven-native-image-interpretation-v5", "raven-native-image-interpretation-mixed-v5",
    "raven-native-image-observation-v1", "raven-native-image-educational-v1", "raven-native-image-educational-v2", "raven-native-image-educational-mixed-v1",
})
# ``outside_sources`` (M5.3) exists only from the v5 contract on, whose
# instructions tell the model to answer from general knowledge without [S#].
# v6 (M13 T19) changes only what each source header shows the model (book,
# lesson, pages) and forbids model-written page numbers; every v5 rule holds.
# v7 (M13 F2) changes only how the label is shown (a plain ``[S1] ...`` line
# before each excerpt) and how the citation rule is worded; every v5 rule
# holds.  v5 and v6 stay here so rows stored before v7 keep validating.
# v9 (2026-11-02) asks for a complete, detailed answer; every v5 rule holds.
# v10 (2026-11-02, English, plan then answer) keeps every v5 citation rule.
_OUTSIDE_SOURCES_PROMPT_VERSIONS = frozenset({
    "raven-native-image-interpretation-mixed-v3", "raven-native-image-interpretation-mixed-v4",
    "raven-native-image-interpretation-mixed-v5", "raven-native-image-educational-mixed-v1",
    "raven-native-library-answer-v5", "raven-native-library-answer-v6", "raven-native-library-answer-v7", "raven-native-library-answer-v8",
    "raven-native-library-answer-v9", "raven-native-library-answer-v10",
    # v11 (plan 2026-11-08 A5): the language rule also closes the user turn.
    "raven-native-library-answer-v11",
    # v12 (student-modes plan 2026-11-09): still outside_sources when uncited,
    # but its text carries no fixed declaration (see below).
    "raven-native-library-answer-v12",
})
#: The versions whose stored ``outside_sources`` text must carry one fixed
#: declaration (M5.3).  From v12 on (owner, 2026-11-09) the model says it in its
#: own words when it must, and the service adds no fixed line.
_DECLARED_OUTSIDE_SOURCES_PROMPT_VERSIONS = _OUTSIDE_SOURCES_PROMPT_VERSIONS - {"raven-native-library-answer-v12"}


def outside_sources_declaration_required(prompt_version: str) -> bool:
    """Whether an ``outside_sources`` answer of ``prompt_version`` stores a fixed declaration."""

    return prompt_version in _DECLARED_OUTSIDE_SOURCES_PROMPT_VERSIONS
_OUTSIDE_SOURCES_FALLBACK_STATUSES = frozenset({"none", "reranker_fallback", "rewrite_fallback", "no_context"})
_OUTSIDE_SOURCES_SOURCED_CITATION_STATUSES = frozenset({"missing", "unknown_stripped", "unknown_stripped_overflow"})
_OBSERVATION_KINDS = frozenset({"visual_observation"})

# M5.3 (decision ق-ت): the fixed line a library answer that displays no
# citation starts with.  The service adds it, never the model, so the student
# is told in the message itself that the answer is not from the selected
# sources.  Neither text contains ``[S`` or a bracket, so it can never be read
# as a citation marker.  Declared here, beside the decision it accompanies, so
# the worker that writes it (via ``retrieval_context``) and the repository that
# persists it (``crud/jobs.py``) read one value through imports they already
# have.
OUTSIDE_SOURCES_DECLARATIONS: Mapping[str, str] = MappingProxyType({
    "ar": "تنبيه: هذه الإجابة ليست من المصادر المختارة، بل من المعرفة الطبية العامة؛ تحقّق منها في مراجع المقرّر.",
    "en": (
        "Note: This answer is not from the selected sources; it comes from general medical knowledge. "
        "Check it against your course references."
    ),
})
IMAGE_EDUCATIONAL_DECLARATIONS: Mapping[str, str] = MappingProxyType({
    "ar": "هذا تفسير تعليمي للصورة بالاستعانة بالمعرفة الطبية العامة، وليس اقتباسًا من المادة المختارة.",
    "en": "This is an educational interpretation of the image using general medical knowledge, not a quotation from the selected material.",
})
OUTSIDE_SOURCES_SEPARATOR = "\n\n"
# The footer that closes an outside_sources answer since the restored RAG
# behaviour (3c2b076): ``<answer>`` + separator + footer, in the question's
# language.  Declared once here so the renderer (``retrieval_context``), the
# strip and the check below, and the tests read one value.
OUTSIDE_SOURCES_FOOTERS: Mapping[str, str] = MappingProxyType({
    "ar": "المصادر: لا توجد",
    "en": "Sources: None",
})
# 2026-11-05 (owner): "Sources: None" read as if something had gone wrong.  An
# answer with no cited source now closes with a calm line that says where it
# comes from: the assistant's general medical knowledge.  ``general``: no
# material was chosen (plain chat, mobile ``material: none``); ``no_match``: a
# material was chosen but nothing in it matched.  The old footer above stays
# accepted for rows written before.
GENERAL_KNOWLEDGE_FOOTERS: Mapping[str, Mapping[str, str]] = MappingProxyType({
    "general": MappingProxyType({
        "ar": "الإجابة دي من المعرفة الطبية العامة للمساعد.",
        "en": "This answer comes from the assistant's general medical knowledge.",
    }),
    "no_match": MappingProxyType({
        "ar": "مالقيتش الجزء ده في المادة المختارة، فالإجابة دي من المعرفة الطبية العامة للمساعد.",
        "en": "This was not found in the selected material, so this answer comes from the assistant's general medical knowledge.",
    }),
    # Plan 2026-11-08 A7 (G7b): a whole-course question answered from the
    # course's chapter and lesson titles, never from a lesson's text.
    "course_outline": MappingProxyType({
        "ar": "الإجابة دي من فهرس دروس المقرر المختار.",
        "en": "This answer comes from the lesson list of the selected course.",
    }),
})
#: Owner decision 2026-11-19: when the student chose a material and no excerpt
#: matched, this fixed line opens the model's own answer (the model alone wrote
#: it in 3 of 27 measured cases, and the fact line turned two answers into
#: refusals).  An exception to "no fixed replies", decided by the owner.
MATERIAL_NO_MATCH_LEADS: Mapping[str, str] = MappingProxyType({
    "ar": "المادة اللي اخترتها مابتغطيش السؤال ده، فدي إجابة من المعرفة الطبية العامة.",
    "en": "The material you chose does not cover this question, so this answer comes from general medical knowledge.",
})
#: Every footer an uncited answer may close with, old and current.
ALL_OUTSIDE_SOURCES_FOOTERS: tuple[str, ...] = (
    *OUTSIDE_SOURCES_FOOTERS.values(),
    *(text for kind in GENERAL_KNOWLEDGE_FOOTERS.values() for text in kind.values()),
)
# Invisible format characters a copied declaration may carry in front of it:
# zero-width space, non-joiner and joiner, word joiner and the BOM.  None is
# whitespace to ``str.strip``, so each would hide a leading copy.
_INVISIBLE_LEADING = "\u200b\u200c\u200d\u2060\ufeff"


def _lstrip_blank(text: str) -> str:
    """Remove leading whitespace and invisible format characters."""

    stripped = text.lstrip()
    while stripped and stripped[0] in _INVISIBLE_LEADING:
        stripped = stripped[1:].lstrip()
    return stripped


def strip_outside_sources_declarations(text: str) -> str:
    """Remove every fixed declaration, in either language, that opens ``text``.

    The declaration reaches the model again through the conversation history,
    so a model may copy it, in the other language, or in front of an answer
    that does cite a source.  Only the service may declare an answer, so a
    leading copy is removed before the rule runs.  Text that opens with no
    declaration is returned unchanged (byte for byte).
    """

    if not isinstance(text, str):
        raise ValueError("outside-sources answer text is invalid")
    remainder = text
    for footer in ALL_OUTSIDE_SOURCES_FOOTERS:
        while remainder.rstrip().endswith("\n\n" + footer):
            remainder = remainder.rstrip()[:-len("\n\n" + footer)]
    while True:
        candidate = _lstrip_blank(remainder)
        for declaration in (
            *OUTSIDE_SOURCES_DECLARATIONS.values(), *IMAGE_EDUCATIONAL_DECLARATIONS.values(),
            *MATERIAL_NO_MATCH_LEADS.values(),
        ):
            if candidate.startswith(declaration):
                remainder = _lstrip_blank(candidate[len(declaration):])
                break
        else:
            return remainder


#: A sources line or block at the end of an assistant message in any shape it
#: reaches history in: the stored "\n\n" form, or Raven's plain ``content``
#: where every line break is collapsed to a space ("... العين. المصادر: لا
#: توجد"), and a copy the model wrote itself.  History only (2026-11-05).
_TRAILING_SOURCES = re.compile(
    r"\s*(?:📚\s*)?(?:المصادر|Sources)\s*:\s*"
    r"(?:لا توجد|None|(?:(?:•|\[S[1-9][0-9]?\]|[📕📑📝])\s*[^\n•]*\s*)+)\s*$",
    re.IGNORECASE,
)


def strip_trailing_sources_lines(text: str) -> str:
    """``text`` without every sources line or block closing it, in any shape (``_TRAILING_SOURCES``).

    Used for history and for a model answer that copied the line before the
    service appends its own (2026-11-05: "... المصادر: لا توجد\n\nالمصادر: لا توجد").
    """

    cleaned = text
    while True:
        shorter = _TRAILING_SOURCES.sub("", cleaned).rstrip()
        # Longest first: the Arabic "no match" line ends with the whole
        # Arabic "general" line, which must never be cut out of it.
        for footer in sorted(ALL_OUTSIDE_SOURCES_FOOTERS[2:], key=len, reverse=True):
            if shorter.endswith(footer) and (len(shorter) == len(footer) or shorter[-len(footer) - 1].isspace()):
                shorter = shorter[: -len(footer)].rstrip()
                break
        if shorter == cleaned.rstrip():
            return cleaned
        cleaned = shorter


def history_answer_text(text: str) -> str:
    """An assistant message without the service's presentation: marks, sources lines, declarations.

    The model's own words are left exactly as generated, so a caller can judge
    them before ``clean_history_answer`` cuts a loop out of them.
    """

    if not isinstance(text, str):
        raise ValueError("history answer text is invalid")
    cleaned = strip_trailing_sources_lines(remove_presentation_marks(text))
    return strip_outside_sources_declarations(strip_cited_sources_block(cleaned)).strip()


def clean_history_answer(text: str, *, loop_ngram_words: int, loop_min_repeats: int) -> str:
    """An assistant message as the next prompt and summary may see it (plan W1, 2026-11-05).

    Production showed the service's own presentation reaching the model again
    and being copied: the bidi marks, the sources line (Raven's plain text has
    no line breaks, so the strict strips above did not match) and a looping
    answer.  This removes, in order: every invisible direction mark, every
    trailing sources line or block (repeated copies too), every leading fixed
    declaration, and a loop (cut before its first repeated sentence).  The
    stored and delivered answers are not changed.
    """

    cleaned, _ = truncate_loop(history_answer_text(text), ngram_words=loop_ngram_words, min_repeats=loop_min_repeats)
    return cleaned


def outside_sources_declared(content: str) -> bool:
    """True when ``content`` is one fixed declaration, the separator and an answer.

    An answer declared outside the sources cites nothing, so it never carries
    the server's cited-sources block (M13 T20) either.
    """

    if not isinstance(content, str):
        return False
    stripped = strip_outside_sources_declarations(content)
    if stripped != content and any(content.endswith("\n\n" + footer) for footer in ALL_OUTSIDE_SOURCES_FOOTERS):
        return bool(stripped.strip()) and strip_cited_sources_block(stripped) == stripped
    for declaration in (*OUTSIDE_SOURCES_DECLARATIONS.values(), *IMAGE_EDUCATIONAL_DECLARATIONS.values()):
        prefix = declaration + OUTSIDE_SOURCES_SEPARATOR
        if content.startswith(prefix):
            body = content[len(prefix):]
            return (
                bool(body.strip())
                and strip_outside_sources_declarations(body) == body
                and strip_cited_sources_block(body) == body
            )
    return False


# M13 T20 (decision ق-G): the block the service appends under a library
# answer that cites at least one source -- one line per *displayed* cited
# label (M5.8), with the book, lesson and page or slide numbers read from the
# source metadata, never from the model.  It is part of the stored and
# delivered text (no Raven patch), and it is removed again before that text
# is ever used as conversation history, so it never reaches a later prompt
# or summary.  Declared here, beside the outside-sources declaration it
# mirrors, so the renderer (``retrieval_context``), the worker and the
# repository read one value.
CITED_SOURCES_SEPARATOR = "\n\n"
CITED_SOURCES_HEADER = "المصادر:"
_CITED_SOURCES_OPENING = CITED_SOURCES_SEPARATOR + CITED_SOURCES_HEADER + "\n"
_CITED_SOURCE_LINE = re.compile(r"(?:\[S[1-9][0-9]?\] \S|[📕📑📝] \S|• \S)[^\n]*")


def strip_cited_sources_block(text: str) -> str:
    """Remove every cited-sources block that closes ``text`` (M13 T20).

    Only a block of the exact server shape counts: the separator, the
    header, then nothing but ``[S<n>] ...`` lines to the end of the text.
    The model never sees a block (history is stripped), but a copy it wrote
    anyway is removed before the service appends its own, so an answer
    always ends with at most one block, built from the metadata.  Text with
    no closing block is returned unchanged (byte for byte).
    """

    if not isinstance(text, str):
        raise ValueError("cited-sources answer text is invalid")
    remainder = text
    while True:
        opening = max((_CITED_SOURCES_OPENING, "\n\n📚 المصادر:\n"), key=remainder.rfind)
        index = remainder.rfind(opening)
        if index < 0:
            return remainder
        lines = remainder[index + len(opening):].split("\n")
        if not lines or not all(_CITED_SOURCE_LINE.fullmatch(line) for line in lines):
            return remainder
        remainder = remainder[:index]


_NUMBERED_SOURCE_LINE = re.compile(r"• \{\{([1-9][0-9]*)\}\}(.+)")


def cited_source_lines(text: str) -> tuple[tuple[int, str], ...]:
    """The ``(number, "<book> — ص <page>")`` lines of the block closing ``text``, in block order.

    The inverse of ``append_cited_sources_block`` for the ``• {{n}}...``
    lines the service writes, so a client gets exactly the numbers the
    answer text carries.  No block (or an older line shape): ``()``.
    """

    if not isinstance(text, str):
        raise ValueError("cited-sources answer text is invalid")
    opening = max((_CITED_SOURCES_OPENING, "\n\n📚 المصادر:\n"), key=text.rfind)
    index = text.rfind(opening)
    if index < 0 or strip_cited_sources_block(text) != text[:index]:
        return ()
    parsed = []
    for line in text[index + len(opening):].split("\n"):
        match = _NUMBERED_SOURCE_LINE.fullmatch(line)
        if match is None:
            return ()
        parsed.append((int(match.group(1)), match.group(2)))
    return tuple(parsed)


def append_cited_sources_block(answer: str, lines: tuple[str, ...]) -> str:
    """``answer``, then the separator, the header and ``lines``; no lines: unchanged."""

    if not isinstance(answer, str) or not isinstance(lines, tuple):
        raise ValueError("cited-sources block is invalid")
    if not lines:
        return answer
    if not all(isinstance(line, str) and _CITED_SOURCE_LINE.fullmatch(line) for line in lines):
        raise ValueError("cited-sources block line is invalid")
    return answer + _CITED_SOURCES_OPENING + "\n".join(lines)


def _course_ref(value: str) -> str:
    if not isinstance(value, str) or not _COURSE_REF.fullmatch(value):
        raise ValueError("library course_ref is not a canonical academic course reference")
    return value


def _chapter_aliases(values: tuple[str, ...] | list[str], *, name: str) -> tuple[str, ...]:
    if not isinstance(values, (tuple, list)) or len(values) > _MAX_SELECTION_ITEMS:
        raise ValueError(f"{name} must contain at most {_MAX_SELECTION_ITEMS} aliases")
    normalized: set[str] = set()
    for value in values:
        if (
            not isinstance(value, str)
            or not value
            or len(value) > 255
            or any(ord(character) < 32 or 0xD800 <= ord(character) <= 0xDFFF for character in value)
        ):
            raise ValueError(f"{name} must contain bounded catalog aliases")
        normalized.add(value)
    return tuple(sorted(normalized))


def _resource_ids(values: tuple[str | UUID, ...] | list[str | UUID], *, name: str) -> tuple[str, ...]:
    if not isinstance(values, (tuple, list)) or len(values) > _MAX_SELECTION_ITEMS:
        raise ValueError(f"{name} must contain at most {_MAX_SELECTION_ITEMS} UUIDs")
    normalized: set[str] = set()
    for value in values:
        try:
            parsed = value if isinstance(value, UUID) else UUID(value)
        except (TypeError, ValueError, AttributeError):
            raise ValueError(f"{name} must contain UUIDs") from None
        normalized.add(str(parsed))
    return tuple(sorted(normalized))


def _images(values: tuple[NativeImageAttachmentReference, ...] | list[NativeImageAttachmentReference]) -> tuple[NativeImageAttachmentReference, ...]:
    if not isinstance(values, (tuple, list)) or len(values) > _MAX_IMAGE_REFERENCES:
        raise ValueError(f"images must contain at most {_MAX_IMAGE_REFERENCES} verified references")
    if not all(isinstance(value, NativeImageAttachmentReference) for value in values):
        raise ValueError("images must contain verified attachment references")
    # Send order is kept (a PA view then its lateral): the model reads them in turn.
    ordered = tuple(values)
    if len({value.attachment_id for value in ordered}) != len(ordered):
        raise ValueError("images must not repeat an attachment")
    return ordered


def _image_from_payload(value: object) -> NativeImageAttachmentReference:
    if not isinstance(value, dict) or set(value) != {
        "attachment_id", "byte_size", "media_type", "server_handle", "sha256", "source_message_id", "source_revision",
    }:
        raise ValueError("image reference is invalid")
    try:
        return NativeImageAttachmentReference(**value)
    except (TypeError, ValueError) as error:
        raise ValueError("image reference is invalid") from error


@dataclass(frozen=True, slots=True)
class NativeLibraryCourseSelection:
    """One bounded course entry in a v2 native-library snapshot.

    ``public_resource_ids`` (M13 T20) names published course books by id: a
    student who picked books with ``/كتب`` answers from exactly those, not
    from whole chapters.  The key appears in the canonical payload only when
    it is non-empty, so every snapshot stored before T20 keeps its JSON and
    its digest byte for byte.
    """

    course_ref: str
    chapter_refs: tuple[str, ...] = ()
    private_resource_ids: tuple[str, ...] = ()
    public_resource_ids: tuple[str, ...] = ()
    lesson_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "course_ref", _course_ref(self.course_ref))
        object.__setattr__(self, "chapter_refs", _chapter_aliases(self.chapter_refs, name="chapter_refs"))
        object.__setattr__(self, "private_resource_ids", _resource_ids(self.private_resource_ids, name="private_resource_ids"))
        object.__setattr__(self, "public_resource_ids", _resource_ids(self.public_resource_ids, name="public_resource_ids"))
        object.__setattr__(self, "lesson_refs", _chapter_aliases(self.lesson_refs, name="lesson_refs"))
        if set(self.private_resource_ids) & set(self.public_resource_ids):
            raise ValueError("a library resource cannot be both private and public")

    @classmethod
    def from_values(
        cls, *, course_ref: str, chapter_refs: tuple[str, ...] | list[str] = (),
        private_resource_ids: tuple[str | UUID, ...] | list[str | UUID] = (),
        public_resource_ids: tuple[str | UUID, ...] | list[str | UUID] = (),
        lesson_refs: tuple[str, ...] | list[str] = (),
    ) -> "NativeLibraryCourseSelection":
        return cls(
            course_ref, _chapter_aliases(chapter_refs, name="chapter_refs"),
            _resource_ids(private_resource_ids, name="private_resource_ids"),
            _resource_ids(public_resource_ids, name="public_resource_ids"),
            _chapter_aliases(lesson_refs, name="lesson_refs"),
        )

    @property
    def item_count(self) -> int:
        """Source entries this course contributes to the fifty-item bound."""

        return len(self.chapter_refs) + len(self.private_resource_ids) + len(self.public_resource_ids) + len(self.lesson_refs)

    @property
    def canonical_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "chapter_refs": list(self.chapter_refs),
            "course_ref": self.course_ref,
            "private_resource_ids": list(self.private_resource_ids),
        }
        if self.public_resource_ids:
            payload["public_resource_ids"] = list(self.public_resource_ids)
        if self.lesson_refs:
            payload["lesson_refs"] = list(self.lesson_refs)
        return payload


@dataclass(frozen=True, slots=True)
class NativeLibrarySelection:
    """Immutable, server-authorized sources for one native answer request.

    Empty chapter/private lists are valid: they deliberately produce a
    no-context answer path rather than expanding retrieval to an entire
    course.  A selection itself always has exactly one canonical course.
    """

    course_ref: str
    chapter_refs: tuple[str, ...] = ()
    private_resource_ids: tuple[str, ...] = ()
    images: tuple[NativeImageAttachmentReference, ...] = ()
    # A nonempty value is a v2 snapshot.  The legacy fields deliberately
    # remain so pre-v2 canonical JSON and its SHA-256 digest are unchanged.
    course_selections: tuple[NativeLibraryCourseSelection, ...] = ()
    #: Student-modes plan 2026-11-09 (owner): a question with images and no
    #: chosen material.  Its canonical form is ``native-image-question-v1``; it
    #: names no course, so no search runs and the images go straight to the model.
    images_only: bool = False

    def __post_init__(self) -> None:
        if self.images_only:
            if self.course_selections or self.course_ref or self.chapter_refs or self.private_resource_ids:
                raise ValueError("an image question selection names no material")
            object.__setattr__(self, "images", _images(self.images))
            if not self.images:
                raise ValueError("an image question selection needs at least one image")
            return
        if self.course_selections:
            if len(self.course_selections) > _MAX_SELECTION_COURSES:
                raise ValueError(f"course_selections must contain at most {_MAX_SELECTION_COURSES} courses")
            if not all(isinstance(value, NativeLibraryCourseSelection) for value in self.course_selections):
                raise ValueError("course_selections must contain validated course selections")
            ordered = tuple(sorted(self.course_selections, key=lambda value: value.course_ref))
            if len({value.course_ref for value in ordered}) != len(ordered):
                raise ValueError("course_selections must not repeat a course")
            if sum(value.item_count for value in ordered) > _MAX_SELECTION_ITEMS:
                raise ValueError(f"course_selections must contain at most {_MAX_SELECTION_ITEMS} source entries")
            # v2 has one unambiguous representation.  Do not let a caller
            # smuggle duplicate legacy fields into its durable digest.
            if self.course_ref or self.chapter_refs or self.private_resource_ids:
                raise ValueError("v2 library selection must not include legacy course fields")
            object.__setattr__(self, "course_selections", ordered)
        else:
            object.__setattr__(self, "course_ref", _course_ref(self.course_ref))
        if not self.course_selections:
            object.__setattr__(self, "chapter_refs", _chapter_aliases(self.chapter_refs, name="chapter_refs"))
            object.__setattr__(self, "private_resource_ids", _resource_ids(self.private_resource_ids, name="private_resource_ids"))
        object.__setattr__(self, "images", _images(self.images))
        if len(self.canonical_json.encode("utf-8")) > 16_384:
            raise ValueError("library selection JSON exceeds the durable snapshot limit")

    @classmethod
    def from_values(
        cls,
        *,
        course_ref: str,
        chapter_refs: tuple[str, ...] | list[str] = (),
        private_resource_ids: tuple[str | UUID, ...] | list[str | UUID] = (),
        images: tuple[NativeImageAttachmentReference, ...] | list[NativeImageAttachmentReference] = (),
    ) -> "NativeLibrarySelection":
        return cls(
            course_ref=course_ref,
            chapter_refs=_chapter_aliases(chapter_refs, name="chapter_refs"),
            private_resource_ids=_resource_ids(private_resource_ids, name="private_resource_ids"),
            images=_images(images),
        )

    @classmethod
    def from_course_selections(
        cls, *, course_selections: tuple[NativeLibraryCourseSelection, ...] | list[NativeLibraryCourseSelection],
        images: tuple[NativeImageAttachmentReference, ...] | list[NativeImageAttachmentReference] = (),
    ) -> "NativeLibrarySelection":
        values = tuple(course_selections)
        if not values:
            raise ValueError("v2 library selection requires at least one course")
        return cls(course_ref="", images=_images(images), course_selections=values)

    @classmethod
    def for_images(
        cls, *, images: tuple[NativeImageAttachmentReference, ...] | list[NativeImageAttachmentReference],
    ) -> "NativeLibrarySelection":
        """A question with images and no chosen material (student-modes plan 2026-11-09)."""

        return cls(course_ref="", images=_images(images), images_only=True)

    @property
    def course_entries(self) -> tuple[NativeLibraryCourseSelection, ...]:
        if self.images_only:
            return ()
        if self.course_selections:
            return self.course_selections
        return (NativeLibraryCourseSelection(self.course_ref, self.chapter_refs, self.private_resource_ids),)

    @property
    def public_resource_ids(self) -> tuple[str, ...]:
        """Every book chosen by id (M13 T20), across all course entries, sorted."""

        return tuple(sorted({value for entry in self.course_entries for value in entry.public_resource_ids}))

    @property
    def scope_canonical_json(self) -> str:
        """Stable conversation scope: selected material, never question image."""
        if self.images_only:
            return json.dumps({"format": "native-image-question-v1"}, separators=(",", ":"), sort_keys=True)
        if not self.course_selections:
            return json.dumps(self.course_entries[0].canonical_payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        return json.dumps({"courses": [entry.canonical_payload for entry in self.course_entries], "format": "native-library-selection-v2"}, ensure_ascii=True, separators=(",", ":"), sort_keys=True)

    @property
    def scope_digest(self) -> str:
        return sha256(self.scope_canonical_json.encode("utf-8")).hexdigest()

    @property
    def canonical_json(self) -> str:
        if self.images_only:
            return json.dumps({
                "format": "native-image-question-v1",
                "images": [json.loads(value.canonical_json) for value in self.images],
            }, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        if self.course_selections:
            payload: dict[str, object] = {
                "courses": [entry.canonical_payload for entry in self.course_selections],
                "format": "native-library-selection-v2",
            }
            if self.images:
                payload["images"] = [json.loads(value.canonical_json) for value in self.images]
            return json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        payload = {
            "chapter_refs": list(self.chapter_refs),
            "course_ref": self.course_ref,
            "private_resource_ids": list(self.private_resource_ids),
        }
        # Keep the prior canonical shape when no image is selected so durable
        # pre-image snapshots retain their digest and remain executable.
        if self.images:
            payload["images"] = [json.loads(value.canonical_json) for value in self.images]
        return json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )

    @property
    def digest(self) -> str:
        return sha256(self.canonical_json.encode("utf-8")).hexdigest()

    @classmethod
    def from_canonical_json(cls, value: str) -> "NativeLibrarySelection":
        if not isinstance(value, str) or len(value.encode("utf-8")) > 16_384:
            raise ValueError("library selection JSON is invalid")
        try:
            payload = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise ValueError("library selection JSON is invalid") from None
        if not isinstance(payload, dict):
            raise ValueError("library selection JSON has an invalid shape")
        if set(payload) == {"format", "images"}:
            if payload.get("format") != "native-image-question-v1" or not isinstance(payload.get("images"), list):
                raise ValueError("library selection JSON has an invalid shape")
            try:
                selection = cls.for_images(images=tuple(_image_from_payload(item) for item in payload["images"]))
            except (TypeError, ValueError):
                raise ValueError("library selection JSON has an invalid shape") from None
            if selection.canonical_json != value:
                raise ValueError("library selection JSON is not canonical")
            return selection
        if set(payload) in ({"format", "courses"}, {"format", "courses", "images"}):
            if payload.get("format") != "native-library-selection-v2" or not isinstance(payload.get("courses"), list):
                raise ValueError("library selection JSON has an invalid shape")
            try:
                selection = cls.from_course_selections(
                    course_selections=tuple(NativeLibraryCourseSelection.from_values(**item) for item in payload["courses"]),
                    images=tuple(_image_from_payload(item) for item in payload.get("images", ())),
                )
            except (TypeError, ValueError):
                raise ValueError("library selection JSON has an invalid shape") from None
            if selection.canonical_json != value:
                raise ValueError("library selection JSON is not canonical")
            return selection
        if set(payload) not in ({
            "course_ref", "chapter_refs", "private_resource_ids",
        }, {
            "course_ref", "chapter_refs", "private_resource_ids", "images",
        }):
            raise ValueError("library selection JSON has an invalid shape")
        selection = cls.from_values(
            course_ref=payload["course_ref"],
            chapter_refs=payload["chapter_refs"],
            private_resource_ids=payload["private_resource_ids"],
            images=tuple(_image_from_payload(item) for item in payload.get("images", ())),
        )
        if selection.canonical_json != value:
            raise ValueError("library selection JSON is not canonical")
        return selection


# B9 (release 2026-11-08): a question sent with files (``rag_chat_jobs.
# pending_file_keys_json``) waits for them, then answers from its one chosen
# course widened by their private resources.


def require_single_course(selection: NativeLibrarySelection | None) -> NativeLibrarySelection:
    """The selection a waiting question must carry: exactly one chosen course.

    The files are staged into one course (the inbox's ``FileCourse``), so a
    question that waits for them is answered from that one course; anything
    else is refused at acceptance (422) rather than guessed at dispatch.
    """

    if not isinstance(selection, NativeLibrarySelection) or len(selection.course_entries) != 1:
        raise ValueError("a question waiting for files needs exactly one chosen course")
    return selection


def widen_selection_with_files(
    selection: NativeLibrarySelection, resource_ids: tuple[UUID | str, ...] | list[UUID | str] | set[UUID | str],
) -> NativeLibrarySelection:
    """The question's selection once the files sent with it are ready: exactly those files.

    Student-modes plan 2026-11-09 (owner): a question sent with files is
    answered from those files only, inside their one course -- not from the
    whole chosen material widened by them.  The images are kept, so the
    result's ``digest`` is the acceptance digest of this narrower choice.
    """

    selection = require_single_course(selection)
    added = tuple(sorted({str(UUID(str(value))) for value in resource_ids}))
    if selection.course_selections:
        entry = selection.course_selections[0]
        return NativeLibrarySelection.from_course_selections(
            course_selections=(NativeLibraryCourseSelection.from_values(
                course_ref=entry.course_ref, private_resource_ids=added,
            ),),
            images=selection.images,
        )
    return NativeLibrarySelection.from_values(
        course_ref=selection.course_ref, private_resource_ids=added, images=selection.images,
    )


def is_widened_selection(
    stored: NativeLibrarySelection, accepted: NativeLibrarySelection, *, pending_keys: tuple[str, ...] | list[str],
) -> bool:
    """Whether ``stored`` is ``accepted`` widened by at most one file per pending key.

    An acceptance replayed after the dispatcher widened its job (the files
    became ready) is the same question, not a conflicting one.
    """

    if len(stored.course_entries) != 1 or len(accepted.course_entries) != 1:
        return False
    # Student-modes plan 2026-11-09: the stored choice is exactly the sent files.
    added = set(stored.course_entries[0].private_resource_ids)
    if not added or len(added) > len(pending_keys):
        return False
    return widen_selection_with_files(accepted, added).canonical_json == stored.canonical_json


@dataclass(frozen=True, slots=True)
class NativeAnswerDecision:
    """Small server-derived terminal quality snapshot for a native answer.

    The snapshot holds terminal quality and bounded native LMS IDs required
    to reauthorize delivery. Chunk provenance stays in ``retrieval_results``.
    """

    outcome: str
    finish_reason: str | None
    citation_status: str
    valid_citation_count: int
    unknown_citation_count: int
    source_count: int
    threshold_status: str
    post_processing_status: str
    query_status: str
    fallback_status: str
    prompt_version: str
    cited_sentence_count: int = 0
    answer_sentence_count: int = 0
    sentence_count_overflow: bool = False
    # Present only when the service, after validating the provider's structured
    # output in the verified image-only branch, classifies it as a limited
    # observation.  It is never a browser or model metadata field.
    observation_kind: str | None = None
    # Backend-only v3 projection; never added to bridge callback/terminal fields.
    response_kind: str | None = None
    service_grounding_outcome: str | None = None
    # Exact native lesson provenance is committed atomically with the answer.
    # None identifies legacy answers whose prompt access cannot be proved.
    lms_access_contract: str | None = None
    lms_source_lessons: tuple[LmsSourceLessons, ...] | None = None
    #: Why the first answer was rejected and regenerated once (2026-11-08):
    #: ``empty``, ``repetitive``, ``echo`` or ``incomplete``; ``None`` when it was not.
    regeneration_reason: str | None = None
    #: Whether the delivered answer is still one the model stopped too early
    #: (plan 2026-11-08 A3); ``None`` when the check did not apply.  Such an
    #: answer never re-enters a later prompt (A4).
    answer_incomplete: bool | None = None
    #: The record-only citation-support check (plan 2026-11-08 A6).
    citation_support_status: str | None = None
    citation_supported_count: int | None = None
    citation_low_support_count: int | None = None
    #: "English then Arabic" (plan 2026-11-08 A8); ``None`` when it did not run.
    pivot_status: str | None = None
    #: Plan 2026-11-23, E25: whether this answer's conversation may need a
    #: summary.  ``False`` (proved by an over-estimate) means delivery queues
    #: none; ``None`` (the check off, or an older row) queues one as before.
    summary_due: bool | None = None

    def __post_init__(self) -> None:
        if self.pivot_status is not None and self.pivot_status not in PIVOT_STATUSES:
            raise ValueError("native answer pivot status is invalid")
        if self.regeneration_reason is not None and self.regeneration_reason not in REGENERATION_REASONS:
            raise ValueError("native answer decision regeneration reason is invalid")
        if self.answer_incomplete is not None and not isinstance(self.answer_incomplete, bool):
            raise ValueError("native answer decision incomplete flag is invalid")
        if self.summary_due is not None and not isinstance(self.summary_due, bool):
            raise ValueError("native answer decision summary flag is invalid")
        if self.citation_support_status is not None and self.citation_support_status not in CITATION_SUPPORT_STATUSES:
            raise ValueError("native answer citation support status is invalid")
        support_counts = (self.citation_supported_count, self.citation_low_support_count)
        if self.citation_support_status == "scored":
            if any(
                not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 20
                for value in support_counts
            ):
                raise ValueError("native answer citation support counts are invalid")
        elif any(value is not None for value in support_counts):
            raise ValueError("native answer citation support counts need a scored status")
        if self.lms_access_contract is not None or self.lms_source_lessons is not None:
            if self.lms_access_contract != LMS_ACCESS_CONTRACT or self.lms_source_lessons is None:
                raise ValueError("native answer LMS provenance is invalid")
            lms_groups_payload(self.lms_source_lessons)
            if sum(len(group.lessons) for group in self.lms_source_lessons) > self.source_count:
                raise ValueError("native answer LMS source count is invalid")
        if self.outcome not in _ANSWER_OUTCOMES:
            raise ValueError("native answer outcome is invalid")
        if self.citation_status not in _CITATION_STATUSES:
            raise ValueError("native answer citation status is invalid")
        if self.threshold_status not in _THRESHOLD_STATUSES:
            raise ValueError("native answer threshold status is invalid")
        if self.post_processing_status not in _POST_PROCESSING_STATUSES:
            raise ValueError("native answer post-processing status is invalid")
        if self.query_status not in _QUERY_STATUSES:
            raise ValueError("native answer query status is invalid")
        if self.fallback_status not in _FALLBACK_STATUSES:
            raise ValueError("native answer fallback status is invalid")
        if self.prompt_version not in _PROMPT_VERSIONS:
            raise ValueError("native answer prompt version is invalid")
        if self.finish_reason is not None and self.finish_reason not in VALID_ANSWER_FINISH_REASONS:
            raise ValueError("native answer finish reason is invalid")
        for value, name in (
            (self.valid_citation_count, "valid citation count"),
            (self.unknown_citation_count, "unknown citation count"),
            (self.source_count, "source count"),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 20:
                raise ValueError(f"native answer {name} is invalid")
        for value, name in (
            (self.cited_sentence_count, "cited sentence count"),
            (self.answer_sentence_count, "answer sentence count"),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 255:
                raise ValueError(f"native answer {name} is invalid")
        if not isinstance(self.sentence_count_overflow, bool):
            raise ValueError("native answer sentence count overflow is invalid")
        if self.observation_kind is not None and (
            not isinstance(self.observation_kind, str) or self.observation_kind not in _OBSERVATION_KINDS
        ):
            raise ValueError("native answer observation kind is invalid")
        if self.prompt_version in _IMAGE_V3_PROMPT_VERSIONS:
            if not isinstance(self.response_kind, str) or self.response_kind not in {"image_interpretation", "clarification", "answer"} or self.observation_kind is not None:
                raise ValueError("v3 image response kind is invalid")
            if self.response_kind == "answer":
                if self.service_grounding_outcome == "material_rejected":
                    if self.outcome != "outside_sources" or self.source_count < 1 or self.valid_citation_count or self.cited_sentence_count:
                        raise ValueError("v3 rejected material decision is invalid")
                elif self.valid_citation_count < 1 or self.source_count < 1 or self.outcome != "model":
                    raise ValueError("v3 source answer requires cited material")
            elif self.valid_citation_count or self.cited_sentence_count:
                raise ValueError("v3 image interpretation or clarification cannot cite")
            if self.prompt_version == "raven-native-image-interpretation-v3" and self.source_count:
                raise ValueError("v3 image-only decision cannot have material")
            if self.prompt_version == "raven-native-image-interpretation-mixed-v3" and not self.source_count:
                raise ValueError("v3 mixed decision requires sent material")
            if self.service_grounding_outcome is not None and (self.service_grounding_outcome != "material_rejected" or self.response_kind != "answer"):
                raise ValueError("v3 service grounding outcome is invalid")
        elif self.response_kind is not None or self.service_grounding_outcome is not None:
            raise ValueError("response kind is reserved for v3 image decisions")
        if self.cited_sentence_count > self.answer_sentence_count:
            raise ValueError("native answer cited sentence count exceeds answer sentence count")
        if self.outcome in {"no_context", "clarification"} and (
            self.finish_reason is not None
            or self.citation_status != "not_applicable"
            or self.valid_citation_count != 0
            or self.unknown_citation_count != 0
            or self.source_count != 0
            or self.fallback_status != self.outcome
            or self.cited_sentence_count != 0
            or self.answer_sentence_count != 0
            or self.sentence_count_overflow
        ):
            raise ValueError("no-context native answer decision is invalid")
        if self.outcome == "model":
            if self.citation_status == "not_applicable" and (
                self.source_count != 0 or self.valid_citation_count != 0 or self.unknown_citation_count != 0
            ):
                raise ValueError("not-applicable citation decision is invalid")
            if self.citation_status == "missing" and (
                self.source_count == 0 or self.valid_citation_count != 0 or self.unknown_citation_count != 0
            ):
                raise ValueError("missing citation decision is invalid")
            if self.citation_status == "valid" and (
                self.source_count == 0 or self.valid_citation_count == 0 or self.unknown_citation_count != 0
            ):
                raise ValueError("valid citation decision is invalid")
            if self.citation_status in {"unknown_stripped", "unknown_stripped_overflow"} and (
                self.source_count == 0 or self.unknown_citation_count == 0
            ):
                raise ValueError("unknown citation decision is invalid")
            if self.citation_status == "unknown_stripped_overflow" and self.unknown_citation_count != 20:
                raise ValueError("overflow citation decision is invalid")
            # M5.3 (decision ق-ت): from the v5 contract on, a library answer
            # that displays no valid citation is ``outside_sources``, never
            # ``model``.  Repeated here so a worker regression cannot store an
            # uncited library answer without its declaration.  Plain chat
            # (``raven-native-answer-v1``) and the image-only observation
            # (``raven-native-image-observation-v1``) use other versions.
            if self.prompt_version in _OUTSIDE_SOURCES_PROMPT_VERSIONS and (
                self.valid_citation_count < 1 or self.source_count < 1
            ):
                raise ValueError("uncited v5+ library answer must be outside_sources")
        if self.outcome == "outside_sources":
            # A completed model answer that displays no citation.  With no
            # source sent (the general-knowledge prompt) it is the former
            # ``no_context`` case; with sources sent, none was cited.
            if (
                self.finish_reason is None
                or self.fallback_status not in _OUTSIDE_SOURCES_FALLBACK_STATUSES
                or self.observation_kind is not None
                or self.valid_citation_count != 0
                or self.cited_sentence_count != 0
                or self.prompt_version not in _OUTSIDE_SOURCES_PROMPT_VERSIONS
            ):
                raise ValueError("outside-sources native answer decision is invalid")
            general = self.source_count == 0
            if general != (self.fallback_status == "no_context"):
                raise ValueError("outside-sources native answer decision is invalid")
            if general and (self.citation_status != "not_applicable" or self.unknown_citation_count != 0):
                raise ValueError("outside-sources native answer decision is invalid")
            if not general and (
                self.citation_status not in _OUTSIDE_SOURCES_SOURCED_CITATION_STATUSES
                or (self.citation_status == "missing") != (self.unknown_citation_count == 0)
                or (self.citation_status == "unknown_stripped_overflow" and self.unknown_citation_count != 20)
            ):
                raise ValueError("outside-sources native answer decision is invalid")
        if self.observation_kind is not None and (
            self.outcome != "model"
            or self.citation_status != "not_applicable"
            or self.source_count != 0
            or self.valid_citation_count != 0
            or self.unknown_citation_count != 0
            or self.prompt_version != "raven-native-image-observation-v1"
        ):
            raise ValueError("native visual observation decision is invalid")

    @property
    def canonical_json(self) -> str:
        value = {
            "citation_status": self.citation_status,
            "cited_sentence_count": self.cited_sentence_count,
            "fallback_status": self.fallback_status,
            "finish_reason": self.finish_reason,
            "outcome": self.outcome,
            "post_processing_status": self.post_processing_status,
            "prompt_version": self.prompt_version,
            "query_status": self.query_status,
            "answer_sentence_count": self.answer_sentence_count,
            "sentence_count_overflow": self.sentence_count_overflow,
            "source_count": self.source_count,
            "threshold_status": self.threshold_status,
            "unknown_citation_count": self.unknown_citation_count,
            "valid_citation_count": self.valid_citation_count,
        }
        if self.lms_source_lessons is not None:
            value["lms_access_contract"] = self.lms_access_contract
            value["lms_source_lessons"] = lms_groups_payload(self.lms_source_lessons)
        if self.observation_kind is not None:
            value["observation_kind"] = self.observation_kind
        if self.response_kind is not None:
            value["response_kind"] = self.response_kind
        if self.service_grounding_outcome is not None:
            value["service_grounding_outcome"] = self.service_grounding_outcome
        if self.regeneration_reason is not None:
            value["regeneration_reason"] = self.regeneration_reason
        for name in (
            "answer_incomplete", "citation_support_status", "citation_supported_count", "citation_low_support_count",
            "pivot_status", "summary_due",
        ):
            if getattr(self, name) is not None:
                value[name] = getattr(self, name)
        return json.dumps(
            value,
            ensure_ascii=False, separators=(",", ":"), sort_keys=True,
        )

    @classmethod
    def from_canonical_json(cls, value: str) -> "NativeAnswerDecision":
        if not isinstance(value, str) or len(value.encode("utf-8")) > 32_768:
            raise ValueError("native answer decision JSON is invalid")
        try:
            payload = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise ValueError("native answer decision JSON is invalid") from None
        expected = {
            "outcome", "finish_reason", "citation_status", "valid_citation_count", "unknown_citation_count", "source_count",
            "threshold_status", "post_processing_status", "query_status", "fallback_status", "prompt_version",
            "cited_sentence_count", "answer_sentence_count", "sentence_count_overflow",
        }
        if not isinstance(payload, dict):
            raise ValueError("native answer decision JSON has an invalid shape")
        provenance = {"lms_access_contract", "lms_source_lessons"}
        if provenance & set(payload):
            if not provenance <= set(payload):
                raise ValueError("native answer decision LMS provenance is incomplete")
            expected |= provenance
            payload["lms_source_lessons"] = parse_lms_groups(payload["lms_source_lessons"])
        # ``regeneration_reason`` and the plan 2026-11-08 fields may accompany any shape.
        shape = set(payload) - _OPTIONAL_DECISION_FIELDS
        if shape not in (expected, expected | {"observation_kind"}, expected | {"response_kind"}, expected | {"response_kind", "service_grounding_outcome"}):
            raise ValueError("native answer decision JSON has an invalid shape")
        try:
            decision = cls(**payload)
        except (TypeError, ValueError) as error:
            raise ValueError("native answer decision JSON is invalid") from error
        if decision.canonical_json != value:
            raise ValueError("native answer decision JSON is not canonical")
        return decision
