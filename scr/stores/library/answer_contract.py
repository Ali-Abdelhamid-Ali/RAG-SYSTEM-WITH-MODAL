"""Strict, provider-neutral contract for source-grounded answer output.

The model is allowed to produce only a terminal answer choice, user-visible
text, and source labels.  Retrieval, provider, timing, and persistence
metadata are service-owned and deliberately absent from this contract.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Literal, Mapping, Sequence
from types import MappingProxyType


CITED_LITERAL_REFUSALS: Mapping[str, str] = MappingProxyType({
    "ar": "النصوص المتاحة لا تثبت القيم المطلوبة. اختر المستند أو المقطع الذي يحتوي عليها، ثم أعد السؤال.",
    "en": "The available excerpts do not establish the requested values. Select the document or passage that contains them, then ask again.",
})


#: The sourced contracts whose fixed cited-literal refusal is recognised (v8
#: introduced it; v9 keeps every v8 rule).
_CITED_LITERAL_REFUSAL_PROMPT_VERSIONS = frozenset({
    "raven-native-library-answer-v8", "raven-native-library-answer-v9",
})


def is_canonical_cited_literal_refusal(content: str, *, prompt_version: str, outcome: str, source_count: int,
    valid_citation_count: int, cited_sentence_count: int) -> bool:
    """A fixed v8/v9 source-refusal is not a general-medical answer declaration.

    The same canonical decision still records the actual source count. This
    exception never licenses arbitrary unprefixed model prose or a legacy
    version. All lease, owner, digest and idempotency checks remain downstream.
    """
    return bool(
        prompt_version in _CITED_LITERAL_REFUSAL_PROMPT_VERSIONS
        and outcome == "outside_sources" and source_count > 0
        and valid_citation_count == 0 and cited_sentence_count == 0
        and type(content) is str and content in CITED_LITERAL_REFUSALS.values()
    )


AnswerKind = Literal["answer", "clarification", "insufficient_sources", "visual_observation", "image_interpretation"]
_BASE_KINDS = frozenset(("answer", "clarification", "insufficient_sources"))
_VISUAL_OBSERVATION_KIND = "visual_observation"
_LABEL = re.compile(r"S[1-9][0-9]*\Z")
_INLINE_LABEL = re.compile(r"\[(S[0-9]+)\]")
# A grouped inline marker: a bracket holding labels and label ranges, e.g.
# ``[S1, S2]``, ``[S1-S3]``, ``[S1، S2]`` or ``[ S2 ]``.  ``_INLINE_LABEL`` only
# sees the canonical ``[S1]``, so without this a grouped marker naming an
# undeclared or unsent label would reach the student with no source under it.
_GROUPED_INLINE_ITEM = r"S[0-9]+(?:\s*[-\u2013\u2014]\s*S[0-9]+)?"
_GROUPED_INLINE_MARKER = re.compile(
    r"\[\s*(" + _GROUPED_INLINE_ITEM + r"(?:\s*[,\u060c;\u061b]\s*" + _GROUPED_INLINE_ITEM + r")*)\s*\]"
)
_GROUPED_INLINE_PART = re.compile(r"(S[0-9]+)(?:\s*[-\u2013\u2014]\s*(S[0-9]+))?")
_MAX_TEXT_BYTES = 60_000
_MAX_CITATIONS = 20
_REQUIRED_FIELDS = frozenset(("kind", "text", "citations"))
_MAX_STREAM_BYTES = _MAX_TEXT_BYTES + 4_000


class AnswerContractError(ValueError):
    """The one provider result cannot safely become a durable answer."""


@dataclass(frozen=True, slots=True)
class StructuredAnswer:
    """Validated, provider-generated fields only.

    ``citation_labels`` names labels retained in the prompt that was actually
    sent to the provider.  It never carries source text or service metadata.
    ``inline_citation_labels`` names, in first-appearance order and without
    duplicates, the declared labels the text marks inline, canonical and
    grouped markers alike; it is always a subset of ``citation_labels``.
    """

    kind: AnswerKind
    text: str
    citation_labels: tuple[str, ...]
    inline_citation_labels: tuple[str, ...]


class StructuredAnswerTextStreamDecoder:
    """Emit only decoded ``text`` characters from an incremental JSON object.

    The caller still validates the complete provider output with
    :func:`parse_structured_answer` at the terminal boundary.  This decoder
    never turns a JSON fragment, labels, or service-shaped metadata into a
    user-visible delta.
    """

    def __init__(self) -> None:
        self._state = "start"
        self._key: str | None = None
        self._key_raw = ""
        self._escape = False
        self._unicode = ""
        self._pending_high_surrogate: int | None = None
        self._nested_depth = 0
        self._stream_bytes = 0
        self._text_started = False
        self._text_finished = False

    def feed(self, chunk: object) -> tuple[str, ...]:
        if not isinstance(chunk, str) or not chunk:
            raise AnswerContractError("structured answer stream chunk is invalid")
        self._stream_bytes += _utf8_size(chunk)
        if self._stream_bytes > _MAX_STREAM_BYTES:
            raise AnswerContractError("structured answer stream exceeds the bound")
        emitted: list[str] = []
        for character in chunk:
            self._consume(character, emitted)
        return tuple(emitted)

    def finish(self) -> None:
        """Assert that a complete text string was observed before terminal parse."""

        if not self._text_finished or self._escape or self._unicode or self._pending_high_surrogate is not None:
            raise AnswerContractError("structured answer stream ended before text completed")

    def _consume(self, character: str, emitted: list[str]) -> None:
        if self._state == "start":
            if character.isspace():
                return
            if character != "{":
                raise AnswerContractError("structured answer stream must begin with an object")
            self._state = "key_or_end"
            return
        if self._state == "key_or_end":
            if character.isspace():
                return
            if character == '"':
                self._key_raw = '"'
                self._state = "key"
                return
            if character == "}":
                self._state = "after_object"
                return
            raise AnswerContractError("structured answer stream key is invalid")
        if self._state == "key":
            self._key_raw += character
            if character == '"' and not self._escape:
                try:
                    self._key = json.loads(self._key_raw)
                except json.JSONDecodeError as error:
                    raise AnswerContractError("structured answer stream key is invalid") from error
                if not isinstance(self._key, str):
                    raise AnswerContractError("structured answer stream key is invalid")
                self._state = "colon"
                return
            self._escape = character == "\\" and not self._escape
            if character != "\\" and self._escape:
                self._escape = False
            return
        if self._state == "colon":
            if character.isspace():
                return
            if character != ":":
                raise AnswerContractError("structured answer stream lacks a key separator")
            self._state = "value_start"
            return
        if self._state == "value_start":
            if character.isspace():
                return
            if self._key == "text":
                if self._text_started or character != '"':
                    raise AnswerContractError("structured answer stream text is invalid")
                self._text_started = True
                self._state = "text"
                return
            self._begin_skipped_value(character)
            return
        if self._state == "text":
            self._consume_text_character(character, emitted)
            return
        if self._state == "skip":
            self._consume_skipped_value(character)
            return
        if self._state == "after_value":
            if character.isspace():
                return
            if character == ",":
                self._state = "key_or_end"
                return
            if character == "}":
                self._state = "after_object"
                return
            raise AnswerContractError("structured answer stream value separator is invalid")
        if self._state == "after_object":
            if not character.isspace():
                raise AnswerContractError("structured answer stream has trailing data")

    def _begin_skipped_value(self, character: str) -> None:
        self._state = "skip"
        self._nested_depth = 0
        self._skip_in_string = False
        self._skip_escape = False
        self._consume_skipped_value(character)

    def _consume_skipped_value(self, character: str) -> None:
        if self._skip_in_string:
            if character == '"' and not self._skip_escape:
                self._skip_in_string = False
            self._skip_escape = character == "\\" and not self._skip_escape
            if character != "\\" and self._skip_escape:
                self._skip_escape = False
            return
        if character == '"':
            self._skip_in_string = True
            return
        if character in "[{":
            self._nested_depth += 1
            return
        if character in "]}":
            if self._nested_depth:
                self._nested_depth -= 1
                return
            if character == "}":
                self._state = "after_object"
                return
            raise AnswerContractError("structured answer stream value is invalid")
        if character == "," and not self._nested_depth:
            self._state = "key_or_end"

    def _consume_text_character(self, character: str, emitted: list[str]) -> None:
        if self._unicode:
            if character not in "0123456789abcdefABCDEF":
                raise AnswerContractError("structured answer stream unicode escape is invalid")
            self._unicode += character
            if len(self._unicode) == 5:
                self._emit_codepoint(int(self._unicode[1:], 16), emitted)
                self._unicode = ""
                self._escape = False
            return
        if self._escape:
            if character == "u":
                self._unicode = "u"
                return
            escapes = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
            if character not in escapes:
                raise AnswerContractError("structured answer stream escape is invalid")
            self._emit_text(escapes[character], emitted)
            self._escape = False
            return
        if character == "\\":
            self._escape = True
            return
        if character == '"':
            if self._pending_high_surrogate is not None:
                raise AnswerContractError("structured answer stream unicode surrogate is invalid")
            self._text_finished = True
            self._state = "after_value"
            return
        if ord(character) < 0x20:
            raise AnswerContractError("structured answer stream text control is invalid")
        self._emit_text(character, emitted)

    def _emit_codepoint(self, value: int, emitted: list[str]) -> None:
        if 0xD800 <= value <= 0xDBFF:
            if self._pending_high_surrogate is not None:
                raise AnswerContractError("structured answer stream unicode surrogate is invalid")
            self._pending_high_surrogate = value
            return
        if 0xDC00 <= value <= 0xDFFF:
            if self._pending_high_surrogate is None:
                raise AnswerContractError("structured answer stream unicode surrogate is invalid")
            value = 0x10000 + ((self._pending_high_surrogate - 0xD800) << 10) + (value - 0xDC00)
            self._pending_high_surrogate = None
        elif self._pending_high_surrogate is not None:
            raise AnswerContractError("structured answer stream unicode surrogate is invalid")
        self._emit_text(chr(value), emitted)

    def _emit_text(self, value: str, emitted: list[str]) -> None:
        if self._pending_high_surrogate is not None:
            raise AnswerContractError("structured answer stream unicode surrogate is invalid")
        emitted.append(value)


def structured_answer_json_schema(*, allow_visual_observation: bool = False, image_only: bool = False, educational_image_v3: bool = False) -> dict[str, object]:
    """Return the generated-output schema for a compatible provider.

    This schema intentionally has no token, timing, model, run, retrieval, or
    persistence properties.  The service derives those values after parsing.
    Runtime validation below remains authoritative because provider schema
    support is transport-specific.
    """

    if (image_only or educational_image_v3) and allow_visual_observation:
        raise ValueError("educational image-only schema cannot enable legacy observations")
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "text", "citations"],
        "properties": {
            "kind": {
                "type": "string",
                "enum": ((["clarification", "image_interpretation"] if image_only else ["answer", "clarification", "image_interpretation"]) if educational_image_v3 else ["insufficient_sources"]) if (educational_image_v3 or image_only) else sorted(
                    _BASE_KINDS | ({_VISUAL_OBSERVATION_KIND} if allow_visual_observation else set())
                ),
            },
            "text": {"type": "string", "minLength": 1, "maxLength": _MAX_TEXT_BYTES},
            "citations": {
                "type": "array",
                "items": {"type": "string", "pattern": r"^S[1-9][0-9]*$"},
                "uniqueItems": True,
                "maxItems": 0 if image_only else _MAX_CITATIONS,
            },
        },
    }


def parse_structured_answer(
    raw: object,
    *,
    sent_source_labels: Sequence[object],
    allow_visual_observation: bool = False,
    image_only: bool = False,
    educational_image_v3: bool = False,
) -> StructuredAnswer:
    """Parse exactly one complete JSON output against the sent-source set.

    No coercion, unknown-label stripping, or format repair occurs here.  The
    caller must terminally fail the existing job on ``AnswerContractError``;
    it must not schedule another model call.
    """

    allowed = _normalize_sent_labels(sent_source_labels)
    value = _decode_single_json_object(raw)
    if frozenset(value) != _REQUIRED_FIELDS:
        raise AnswerContractError("structured answer fields are invalid")
    kind = value.get("kind")
    if (image_only or educational_image_v3) and allow_visual_observation:
        raise AnswerContractError("educational image-only answer cannot enable legacy observations")
    allowed_kinds = {"insufficient_sources"} if image_only else _BASE_KINDS | ({_VISUAL_OBSERVATION_KIND} if allow_visual_observation else set())
    if educational_image_v3:
        allowed_kinds = {"image_interpretation", "clarification"} | ({"answer"} if not image_only else set())
        if image_only and allowed:
            raise AnswerContractError("image-only educational answer cannot have sent material")
    if not isinstance(kind, str) or kind not in allowed_kinds:
        raise AnswerContractError("structured answer kind is invalid")
    text = value.get("text")
    if not isinstance(text, str) or not text.strip() or _utf8_size(text) > _MAX_TEXT_BYTES:
        raise AnswerContractError("structured answer text is invalid")
    citations = value.get("citations")
    if not isinstance(citations, list) or len(citations) > _MAX_CITATIONS:
        raise AnswerContractError("structured answer citations are invalid")
    normalized_citations: list[str] = []
    for label in citations:
        if not isinstance(label, str) or not _LABEL.fullmatch(label):
            raise AnswerContractError("structured answer citation label is invalid")
        if label not in allowed:
            raise AnswerContractError("structured answer citation was not sent")
        if label in normalized_citations:
            raise AnswerContractError("structured answer citations are duplicated")
        normalized_citations.append(label)
    if kind == "answer":
        if not normalized_citations:
            raise AnswerContractError("structured source-grounded answer has no citations")
    elif normalized_citations:
        raise AnswerContractError("structured non-answer outcome cannot cite sources")
    # Inline markers are another source identifier surface. This verifies
    # their identity only, never whether the cited source supports the claim.
    for label in _INLINE_LABEL.findall(text):
        if not _LABEL.fullmatch(label) or label not in normalized_citations:
            raise AnswerContractError("structured inline citation is invalid or undeclared")
    # Grouped markers are held to the same rule, label by label: the text is
    # delivered byte for byte, so a grouped marker is either fully declared or
    # the whole output fails terminally, like a canonical one.  The grouped
    # pattern also matches every canonical marker, so this one pass yields the
    # inline labels in the order the text shows them.
    inline_labels: list[str] = []
    for marker in _GROUPED_INLINE_MARKER.finditer(text):
        for label in _grouped_inline_labels(marker.group(1), declared=normalized_citations):
            if label not in inline_labels:
                inline_labels.append(label)
    # Keep exact provider-visible whitespace: streamed decoded text and the
    # durable final answer must be byte-for-byte identical.  ``strip`` above
    # is validation only, never output normalization.
    return StructuredAnswer(
        kind=kind, text=text, citation_labels=tuple(normalized_citations),
        inline_citation_labels=tuple(inline_labels),
    )


IMAGE_EDUCATIONAL_HEADINGS = {
    "ar": ("التفسير التعليمي للصورة", "ما تدعمه المادة المختارة"),
    "en": ("Educational interpretation of the image", "What the selected material supports"),
}


def educational_image_material_section(answer: StructuredAnswer, *, language: str, has_sources: bool) -> str:
    """Validate the image policy without repairing provider text.

    Image interpretation has no PDF labels; only the material section can
    carry sent, declared and actually used citations. Legacy v2 is unaffected.
    """
    headings = IMAGE_EDUCATIONAL_HEADINGS["ar" if language == "ar" else "en"]
    all_headings = tuple(h for pair in IMAGE_EDUCATIONAL_HEADINGS.values() for h in pair)
    if answer.kind != "answer":
        if answer.citation_labels or answer.inline_citation_labels or re.search(r"\bS[0-9]+\b", answer.text):
            raise AnswerContractError("educational image interpretation cannot cite material")
        if any(h in answer.text for h in all_headings):
            raise AnswerContractError("uncited educational image answer has invalid sections")
        return ""
    if not has_sources:
        raise AnswerContractError("educational image answer has no material")
    image_heading, material_heading = headings
    # Exact standalone headings deliberately avoid permissive Markdown repair.
    lines = answer.text.splitlines()
    if not lines or lines[0] != image_heading or lines.count(image_heading) != 1 or lines.count(material_heading) != 1:
        raise AnswerContractError("educational image sections are invalid")
    if any(answer.text.count(h) != (1 if h in headings else 0) for h in all_headings):
        raise AnswerContractError("educational image sections are duplicated or mixed-language")
    boundary = lines.index(material_heading)
    image_text = "\n".join(lines[1:boundary])
    material_text = "\n".join(lines[boundary + 1:])
    if not image_text.strip() or not material_text.strip() or re.search(r"\bS[0-9]+\b", image_text):
        raise AnswerContractError("educational image section contains source labels or is empty")
    if set(answer.citation_labels) != set(answer.inline_citation_labels):
        raise AnswerContractError("educational material citation is unused")
    return material_text


def _grouped_inline_labels(body: str, *, declared: Sequence[str]) -> tuple[str, ...]:
    """Expand one grouped marker body, failing on any invalid or undeclared label.

    A range ``S<a>-S<b>`` expands to every label from ``a`` to ``b``; a reversed
    range, or one wider than the citation bound, cannot name declared labels
    only and fails rather than being guessed at.
    """

    labels: list[str] = []
    for part in _GROUPED_INLINE_PART.finditer(body):
        first, last = part.group(1), part.group(2)
        if not _LABEL.fullmatch(first) or (last is not None and not _LABEL.fullmatch(last)):
            raise AnswerContractError("structured inline citation is invalid or undeclared")
        if last is None:
            labels.append(first)
            continue
        start, end = int(first[1:]), int(last[1:])
        if start > end or end - start + 1 > _MAX_CITATIONS:
            raise AnswerContractError("structured inline citation is invalid or undeclared")
        labels.extend(f"S{number}" for number in range(start, end + 1))
    for label in labels:
        if label not in declared:
            raise AnswerContractError("structured inline citation is invalid or undeclared")
    return tuple(labels)


def _utf8_size(value: str) -> int:
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise AnswerContractError("structured answer contains invalid Unicode") from error


def _normalize_sent_labels(values: Sequence[object]) -> frozenset[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise AnswerContractError("sent source labels are invalid")
    labels: set[str] = set()
    for value in values:
        if not isinstance(value, str) or not _LABEL.fullmatch(value) or value in labels:
            raise AnswerContractError("sent source labels are invalid")
        labels.add(value)
    return frozenset(labels)


def _decode_single_json_object(raw: object) -> Mapping[str, Any]:
    if not isinstance(raw, str) or not raw.strip() or _utf8_size(raw) > _MAX_TEXT_BYTES + 4_000:
        raise AnswerContractError("structured answer output is invalid")

    def no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise AnswerContractError("structured answer has duplicate fields")
            result[key] = value
        return result

    try:
        decoded = json.loads(raw, object_pairs_hook=no_duplicates)
    except (json.JSONDecodeError, AnswerContractError) as error:
        raise AnswerContractError("structured answer JSON is invalid") from error
    if not isinstance(decoded, dict):
        raise AnswerContractError("structured answer must be an object")
    return decoded


def canonicalize_validated_citation_markers(text: str, *, cited_labels: Sequence[str]) -> str:
    """Presentation copy of already validated structured text, not raw model text.

    Reuse the structured grammar including bounded ranges. Callers must retain
    the raw text and citation decisions before invoking this display adapter.
    """
    if not isinstance(text, str) or isinstance(cited_labels, str):
        raise AnswerContractError("structured display citations are invalid")
    declared = tuple(cited_labels)
    if any(not isinstance(label, str) or not _LABEL.fullmatch(label) for label in declared):
        raise AnswerContractError("structured display citations are invalid")
    return _GROUPED_INLINE_MARKER.sub(lambda match: "".join(
        "[" + label + "]" for label in _grouped_inline_labels(match.group(1), declared=declared)
    ), text)
