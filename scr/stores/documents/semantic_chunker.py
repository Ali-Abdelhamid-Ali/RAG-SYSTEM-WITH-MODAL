"""LangChain Experimental semantic chunking with exact retained-text provenance.

``langchain_experimental.text_splitter.SemanticChunker`` chooses semantic groups.
It normalizes sentence whitespace and does not expose source offsets or token caps,
so this adapter aligns each returned group monotonically to the one immutable source
text, then applies a separately-declared exact tokenizer hard cap.  It never treats
LangChain's synthetic start indexes as source offsets.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
from importlib.metadata import version as package_version
import json
import math
import re
from time import monotonic
from typing import Callable, Literal, Sequence, get_args

from langchain_core.documents import Document

from scr.stores.embeddings.batching import hybrid_gateway_ceilings


#: B5 (release 2026-11-08): the characters that end a sentence -- the Latin
#: three plus the Arabic question mark (U+061F) and semicolon (U+061B), so an
#: Arabic paragraph is no longer one "sentence".  One constant feeds both the
#: semantic split and the hard-cap boundary search.
SENTENCE_TERMINATORS = ".?!\u061f\u061b"
#: Recorded in the chunking provenance (``sentence_split``); a manifest
#: without it was split on ``.?!`` only.
SENTENCE_SPLIT_VERSION = "latin-arabic-v2"
_TERMINATOR_CLASS = "[" + re.escape(SENTENCE_TERMINATORS) + "]"
_SENTENCE_SPLIT_REGEX = r"(?<=" + _TERMINATOR_CLASS + r")\s+"
#: Plan 2026-11-19 (4.3): a list marker is not a sentence end.  A line that is
#: only "1." / "12." / "a." -- or "1." right after "are:" -- opens a list item,
#: so the split never cuts there and a list stays with its lead-in.  A shape,
#: not words: one or two digits or one Latin letter after a line break or a
#: colon.  Recorded as its own ``sentence_split`` version.
SENTENCE_SPLIT_VERSION_LISTS = "latin-arabic-lists-v3"
_LIST_MARKER_GUARD = r"(?<!\n\d\.)(?<!\n\d\d\.)(?<!\n[A-Za-z]\.)(?<!:\s\d\.)(?<!:\s\d\d\.)"
_SENTENCE_SPLIT_REGEX_LISTS = _LIST_MARKER_GUARD + _SENTENCE_SPLIT_REGEX
_LIST_MARKER_END = re.compile(r"(?:\n(?:\d{1,2}|[A-Za-z])|:\s\d{1,2})\.$")
_VALID_BREAKPOINT_TYPES = frozenset({"percentile", "standard_deviation", "interquartile", "gradient"})

#: How ``SemanticChunkPolicy.min_tokens`` is applied (F9, 2026-11-05).
#:
#: * ``merge`` (default): a document whose whole text fits ``max_tokens`` is one
#:   chunk, and a semantic group under ``min_tokens`` is joined to its
#:   neighbour while the joined text still fits ``max_tokens``.  The upstream
#:   percentile breakpoint always cuts a text of three or more sentences at its
#:   largest distance, however short the text, so a 40-word lesson note was
#:   split into a heading/path line and its content, and the heading chunk then
#:   won the rerank for any question that names the lesson.
#: * ``advisory``: the old behaviour, kept for retained manifests and as an
#:   escape hatch; ``min_tokens`` is recorded but never enforced.
MinTokensMode = Literal["advisory", "merge"]
MIN_TOKENS_MODES: tuple[str, ...] = get_args(MinTokensMode)
DEFAULT_MIN_TOKENS_MODE: MinTokensMode = "merge"
#: ``boundary_reason`` of a chunk this module produced; one vocabulary, read
#: back by ``scr.stores.library.chunk_provenance``.
SemanticBoundaryReason = Literal["langchain_semantic", "token_cap", "whole_document", "min_tokens_merge"]
SEMANTIC_BOUNDARY_REASONS: frozenset[str] = frozenset(get_args(SemanticBoundaryReason))

# This splitter embeds its sentence windows through the signed hybrid gateway,
# so its batch width and per-text token bound are that transport's declared
# ceilings -- not numbers of this module's own.  They were hardcoded here as 8
# and 8192 while the hybrid route's declared ceiling is 16 inputs per request, so
# the semantic ingestion profile issued twice the gateway calls, and twice the
# ledger units, that one request would have covered.  The single declared
# ceiling lives in ``scr.stores.embeddings.batching``; a repository test parses
# this file and fails if a batch number reappears in it.
_EMBEDDING_CEILINGS = hybrid_gateway_ceilings()
MAX_SEMANTIC_EMBEDDING_BATCH_TEXTS = _EMBEDDING_CEILINGS.max_texts
MAX_SEMANTIC_EMBEDDING_TOKENS_PER_TEXT = _EMBEDDING_CEILINGS.max_tokens_per_text


@dataclass(frozen=True)
class SemanticChunkPolicy:
    """Pinned policy for the LangChain semantic proposal plus final token cap."""

    min_tokens: int = 64
    min_tokens_mode: str = DEFAULT_MIN_TOKENS_MODE
    max_tokens: int = 256
    breakpoint_threshold_type: str = "percentile"
    breakpoint_threshold_amount: float = 95.0
    buffer_size: int = 1
    batch_size: int = MAX_SEMANTIC_EMBEDDING_BATCH_TEXTS
    max_units: int = 10_000
    embedding_max_tokens: int = MAX_SEMANTIC_EMBEDDING_TOKENS_PER_TEXT
    max_characters: int = 4_000_000
    timeout_seconds: float = 600.0

    def __post_init__(self) -> None:
        if self.min_tokens_mode not in MIN_TOKENS_MODES:
            raise ValueError("semantic minimum mode must be advisory or merge")
        if not 0 < self.min_tokens <= self.max_tokens <= 8190:
            raise ValueError("invalid semantic token bounds")
        if self.breakpoint_threshold_type not in _VALID_BREAKPOINT_TYPES:
            raise ValueError("invalid semantic breakpoint type")
        if not math.isfinite(self.breakpoint_threshold_amount):
            raise ValueError("invalid semantic breakpoint amount")
        if self.breakpoint_threshold_type in {"percentile", "gradient"} and not 0 <= self.breakpoint_threshold_amount <= 100:
            raise ValueError("invalid semantic breakpoint amount")
        if self.breakpoint_threshold_type in {"standard_deviation", "interquartile"} and self.breakpoint_threshold_amount < 0:
            raise ValueError("invalid semantic breakpoint amount")
        if not 0 <= self.buffer_size <= 8 or not 1 <= self.batch_size <= MAX_SEMANTIC_EMBEDDING_BATCH_TEXTS:
            raise ValueError("invalid semantic buffer or batch")
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("invalid semantic timeout")
        if (
            self.max_units < 1
            or not 1 <= self.embedding_max_tokens <= MAX_SEMANTIC_EMBEDDING_TOKENS_PER_TEXT
            or self.max_characters < 1
        ):
            raise ValueError("invalid semantic resource limit")


class SemanticDocumentChunker:
    """Use the actual LangChain Experimental splitter without losing source truth."""

    def __init__(
        self,
        *,
        embed: Callable[[list[str]], Sequence[Sequence[float]]],
        token_count: Callable[[str], int],
        embedding_revision: str,
        tokenizer_revision: str,
        policy: SemanticChunkPolicy | None = None,
        keep_list_markers: bool = False,
    ) -> None:
        if not embedding_revision or not tokenizer_revision:
            raise ValueError("pinned embedding and tokenizer revisions are required")
        self.embed = embed
        self.token_count = token_count
        self.policy = policy or SemanticChunkPolicy()
        self.embedding_revision = embedding_revision
        self.tokenizer_revision = tokenizer_revision
        if not isinstance(keep_list_markers, bool):
            raise ValueError("keep_list_markers must be a boolean")
        self.keep_list_markers = keep_list_markers
        self._split_regex = _SENTENCE_SPLIT_REGEX_LISTS if keep_list_markers else _SENTENCE_SPLIT_REGEX
        try:
            self.langchain_experimental_version = package_version("langchain-experimental")
        except Exception:
            # Construction is intentionally offline. split() fails closed if
            # the pinned runtime dependency is unavailable.
            self.langchain_experimental_version = "unavailable"
        self.provenance = {
            "algorithm": "langchain-experimental-semantic-v1",
            "policy": asdict(self.policy),
            "post_semantic_hard_cap": "exact-token-v1",
            "pre_semantic_window_cap": "word-boundary-window-v1",
            "sentence_split": SENTENCE_SPLIT_VERSION_LISTS if keep_list_markers else SENTENCE_SPLIT_VERSION,
            "langchain_experimental_version": self.langchain_experimental_version,
            "embedding_revision": embedding_revision,
            "tokenizer_revision": tokenizer_revision,
        }
        self.fingerprint = sha256(json.dumps(self.provenance, sort_keys=True).encode()).hexdigest()

    def split(self, documents: list[Document]) -> list[Document]:
        deadline = monotonic() + self.policy.timeout_seconds
        if not documents:
            return []
        self._validate_scope(documents)
        if self.langchain_experimental_version != "0.4.2":
            raise ValueError("pinned langchain-experimental version is unavailable")
        if sum(len(document.page_content) for document in documents) > self.policy.max_characters:
            raise ValueError("semantic character budget exceeded")
        text, page_boundaries = _join_documents(documents)
        if not text.strip():
            return []
        merge = self.policy.min_tokens_mode == "merge"
        if merge and _checked_token_count(self.token_count, text) <= self.policy.max_tokens:
            # A short document (a lesson note) is one chunk: no semantic
            # proposal, so no embedding call and no heading-only chunk.
            return self._documents(documents, text, page_boundaries, [(0, len(text), "whole_document", False)], deadline)
        if len(re.split(self._split_regex, text)) > self.policy.max_units:
            raise ValueError("semantic unit budget exceeded")
        sentences = _bounded_semantic_sentences(
            text, self.token_count, self.policy, deadline, split_regex=self._split_regex,
        )
        base = _native_semantic_chunker_class()

        class BoundedSentenceChunker(base):
            def _get_single_sentences_list(self, _text):
                return sentences

        native_class = base if sentences == re.split(self._split_regex, text) else BoundedSentenceChunker
        native = native_class(  # upstream distance and breakpoint algorithm
            embeddings=_BoundedEmbeddings(
                self.embed, self.token_count, self.policy.batch_size, self.policy.embedding_max_tokens, deadline
            ),
            buffer_size=self.policy.buffer_size,
            add_start_index=False,
            breakpoint_threshold_type=self.policy.breakpoint_threshold_type,
            breakpoint_threshold_amount=self.policy.breakpoint_threshold_amount,
            sentence_split_regex=self._split_regex,
            # Character minima are not equivalent to token minima. Avoid
            # pretending this establishes the policy's advisory min_tokens.
            min_chunk_size=None,
        )
        proposed = native.split_text(text)
        if _normalize_whitespace(" ".join(proposed)) != _normalize_whitespace(text):
            raise ValueError("langchain semantic chunks cannot preserve retained text")
        intervals = _align_native_chunks(text, proposed)
        capped = _apply_exact_token_cap(
            text, intervals, self.token_count, self.policy.max_tokens, deadline,
            keep_list_markers=self.keep_list_markers,
        )
        pieces = [
            (start, end, "token_cap" if token_capped else "langchain_semantic", forced)
            for start, end, token_capped, forced in capped
        ]
        if merge:
            pieces = _merge_undersized(
                text, pieces, self.token_count, self.policy.min_tokens, self.policy.max_tokens, deadline,
            )
        return self._documents(documents, text, page_boundaries, pieces, deadline)

    def _documents(
        self,
        documents: Sequence[Document],
        text: str,
        page_boundaries: Sequence[tuple[int, int, int | None]],
        pieces: Sequence[tuple[int, int, str, bool]],
        deadline: float,
    ) -> list[Document]:
        result: list[Document] = []
        for index, (start, end, reason, forced_sentence_split) in enumerate(pieces):
            self._check_deadline(deadline)
            content = text[start:end]
            if not content:
                raise ValueError("semantic alignment produced an empty chunk")
            spans = _source_spans(start, end, page_boundaries)
            pages = list(dict.fromkeys(span["page"] for span in spans if span["page"] is not None))
            result.append(Document(page_content=content, metadata={
                **documents[0].metadata,
                "page": pages[0] if len(pages) == 1 else None,
                "pages": pages,
                "source_spans": spans,
                "start": start,
                "end": end,
                "chunk_index": index,
                "token_count": self._token_count(content),
                "boundary_reason": reason,
                "forced_sentence_split": forced_sentence_split,
                "chunking": self.provenance,
                "chunking_fingerprint": self.fingerprint,
                "text_digest": sha256(content.encode()).hexdigest(),
            }))
        if "".join(chunk.page_content for chunk in result) != text:
            raise ValueError("semantic alignment lost retained text")
        return result

    def _validate_scope(self, documents: Sequence[Document]) -> None:
        for key in ("source", "resource_id", "version_id", "owner_user_id", "course_ref", "chapter_ref"):
            values = {json.dumps(document.metadata.get(key), sort_keys=True) for document in documents}
            if len(values) > 1:
                raise ValueError("semantic split requires one source and authorization scope")

    def _token_count(self, text: str) -> int:
        value = self.token_count(text)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("semantic tokenizer returned an invalid count")
        return value

    @staticmethod
    def _check_deadline(deadline: float) -> None:
        if monotonic() >= deadline:
            raise TimeoutError("semantic chunking deadline exceeded")


def _bounded_semantic_sentences(text, token_count, policy, deadline, *, split_regex=_SENTENCE_SPLIT_REGEX):
    """Split oversized windows at existing whitespace without discarding text."""
    sentences = re.split(split_regex, text)
    index = 0
    while index < len(sentences):
        SemanticDocumentChunker._check_deadline(deadline)
        start = max(0, index - policy.buffer_size)
        end = min(len(sentences), index + policy.buffer_size + 1)
        window = " ".join(sentences[start:end])
        if _checked_token_count(token_count, window) <= policy.embedding_max_tokens:
            index += 1
            continue
        candidates = []
        for position in range(start, end):
            gaps = list(re.finditer(r"\s+", sentences[position].strip()))
            if gaps:
                candidates.append((len(sentences[position]), position, gaps))
        if not candidates:
            raise ValueError("semantic embedding window exceeds token budget without splitting a word")
        _, position, gaps = max(candidates)
        value = sentences[position].strip()
        gap = min(gaps, key=lambda match: abs(match.start() - len(value) / 2))
        sentences[position:position + 1] = [value[:gap.start()], value[gap.end():]]
        if len(sentences) > policy.max_units:
            raise ValueError("semantic unit budget exceeded")
        index = max(0, position - policy.buffer_size)
    if _normalize_whitespace(" ".join(sentences)) != _normalize_whitespace(text):
        raise ValueError("semantic sentence preparation lost source text")
    return sentences


class _BoundedEmbeddings:
    """LangChain ``Embeddings`` facade that preserves signed-provider bounds."""

    def __init__(
        self, embed: Callable[[list[str]], Sequence[Sequence[float]]], token_count: Callable[[str], int],
        batch_size: int, embedding_max_tokens: int, deadline: float,
    ) -> None:
        self._embed, self._token_count = embed, token_count
        self._batch_size, self._embedding_max_tokens, self._deadline = batch_size, embedding_max_tokens, deadline

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if not all(isinstance(text, str) and text for text in texts):
            raise ValueError("semantic embedding input is invalid")
        for text in texts:
            tokens = self._token_count(text)
            if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
                raise ValueError("semantic tokenizer returned an invalid count")
            if tokens > self._embedding_max_tokens:
                raise ValueError("semantic embedding window exceeds token budget")
        result: list[list[float]] = []
        dimension: int | None = None
        for offset in range(0, len(texts), self._batch_size):
            if monotonic() >= self._deadline:
                raise TimeoutError("semantic chunking deadline exceeded")
            batch = texts[offset:offset + self._batch_size]
            guarded = getattr(self._embed, "embed_with_dispatch_guard", None)
            if callable(guarded):
                values = list(guarded(batch, before_dispatch=lambda: SemanticDocumentChunker._check_deadline(self._deadline)))
            else:
                values = list(self._embed(batch))
            if len(values) != len(batch):
                raise ValueError("semantic embedding count mismatch")
            for raw in values:
                try:
                    vector = [float(value) for value in raw]
                except (TypeError, ValueError, OverflowError) as error:
                    raise ValueError("invalid semantic embedding") from error
                if not vector or not all(math.isfinite(value) for value in vector) or max(abs(value) for value in vector) == 0:
                    raise ValueError("invalid semantic embedding")
                dimension = len(vector) if dimension is None else dimension
                if len(vector) != dimension:
                    raise ValueError("invalid semantic embedding")
                result.append(vector)
        return result

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


def _native_semantic_chunker_class():
    try:
        from langchain_experimental.text_splitter import SemanticChunker
    except ImportError as error:
        raise ValueError("langchain-experimental semantic chunker is unavailable") from error
    return SemanticChunker


def _join_documents(documents: Sequence[Document]) -> tuple[str, list[tuple[int, int, int | None]]]:
    values: list[str] = []
    boundaries: list[tuple[int, int, int | None]] = []
    offset = 0
    for document in documents:
        value = document.page_content
        if not isinstance(value, str):
            raise ValueError("semantic document text is invalid")
        page = document.metadata.get("page")
        if page is not None and (type(page) is not int or page < 0):
            raise ValueError("invalid source page")
        values.append(value)
        boundaries.append((offset, offset + len(value), page))
        offset += len(value) + 2
    return "\n\n".join(values), boundaries


def _normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


def _align_native_chunks(text: str, chunks: Sequence[object]) -> list[tuple[int, int]]:
    """Align normalized upstream chunks monotonically, preserving every raw char."""
    source_tokens = list(re.finditer(r"\S+", text))
    cursor = 0
    raw_start = 0
    intervals: list[tuple[int, int]] = []
    for chunk in chunks:
        if not isinstance(chunk, str) or not chunk:
            raise ValueError("langchain semantic chunk is invalid")
        native_tokens = re.findall(r"\S+", chunk)
        if not native_tokens or cursor + len(native_tokens) > len(source_tokens):
            raise ValueError("langchain semantic chunk cannot align to retained text")
        expected = [match.group(0) for match in source_tokens[cursor:cursor + len(native_tokens)]]
        if native_tokens != expected:
            raise ValueError("langchain semantic chunk cannot align to retained text")
        cursor += len(native_tokens)
        raw_end = source_tokens[cursor - 1].end()
        if raw_end <= raw_start:
            raise ValueError("langchain semantic chunk alignment is invalid")
        intervals.append((raw_start, raw_end))
        raw_start = raw_end
    if cursor != len(source_tokens):
        raise ValueError("langchain semantic chunks omit retained text")
    if intervals:
        intervals[-1] = (intervals[-1][0], len(text))
    return intervals


def _apply_exact_token_cap(
    text: str,
    intervals: Sequence[tuple[int, int]],
    token_count: Callable[[str], int],
    maximum: int,
    deadline: float,
    *,
    keep_list_markers: bool = False,
) -> list[tuple[int, int, bool, bool]]:
    """Cap LangChain groups without discarding text or needlessly cutting sentences."""
    result: list[tuple[int, int, bool, bool]] = []
    for start, end in intervals:
        current = start
        while current < end:
            if monotonic() >= deadline:
                raise TimeoutError("semantic chunking deadline exceeded")
            value = _checked_token_count(token_count, text[current:end])
            if value <= maximum:
                result.append((current, end, current != start, False))
                break
            lo, hi, best = current + 1, end, current
            while lo <= hi:
                midpoint = (lo + hi) // 2
                count = _checked_token_count(token_count, text[current:midpoint])
                if count <= maximum:
                    best, lo = midpoint, midpoint + 1
                else:
                    hi = midpoint - 1
            if best == current:
                raise ValueError("one character exceeds token budget")
            # SemanticChunker made the group. The cap only selects the last
            # complete sentence it can retain; word/character fallback is an
            # explicitly marked within-sentence split.
            sentence_end = _last_sentence_boundary(text, current, best, keep_list_markers=keep_list_markers)
            if sentence_end is not None and _checked_token_count(token_count, text[current:sentence_end]) <= maximum:
                result.append((current, sentence_end, True, False))
                current = sentence_end
                continue
            whitespace = text.rfind(" ", current + 1, best)
            if whitespace > current:
                best = whitespace + 1
            while best > current and _checked_token_count(token_count, text[current:best]) > maximum:
                best -= 1
            if best == current:
                raise ValueError("no prefix fits token budget")
            result.append((current, best, True, True))
            current = best
    return result


def _merge_undersized(
    text: str,
    pieces: Sequence[tuple[int, int, str, bool]],
    token_count: Callable[[str], int],
    minimum: int,
    maximum: int,
    deadline: float,
) -> list[tuple[int, int, str, bool]]:
    """Join a piece under ``minimum`` tokens to its neighbour while the join fits ``maximum``.

    One left-to-right pass over contiguous pieces: a short piece joins the one
    before it, or the one after it when it is first, so a heading or a path
    line never stands alone.  A join that would pass ``maximum`` is skipped,
    so the hard cap still holds and no text is moved or lost.
    """

    merged: list[tuple[int, int, str, bool]] = []
    counts: list[int] = []
    for start, end, reason, forced in pieces:
        if monotonic() >= deadline:
            raise TimeoutError("semantic chunking deadline exceeded")
        tokens = _checked_token_count(token_count, text[start:end])
        if merged and (counts[-1] < minimum or tokens < minimum):
            previous_start, previous_end, _previous_reason, previous_forced = merged[-1]
            if previous_end != start:
                raise ValueError("semantic pieces are not contiguous")
            joined = _checked_token_count(token_count, text[previous_start:end])
            if joined <= maximum:
                merged[-1] = (previous_start, end, "min_tokens_merge", previous_forced or forced)
                counts[-1] = joined
                continue
        merged.append((start, end, reason, forced))
        counts.append(tokens)
    return merged


def _checked_token_count(token_count: Callable[[str], int], text: str) -> int:
    value = token_count(text)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("semantic tokenizer returned an invalid count")
    return value


def _last_sentence_boundary(text: str, start: int, end: int, *, keep_list_markers: bool = False) -> int | None:
    """Return a natural sentence end in the original text, never decimal punctuation.

    With ``keep_list_markers`` (plan 2026-11-19, 4.3) a list marker ("\\n1.")
    is not a sentence end either, so the token cap never ends a chunk on one.
    """
    candidate = None
    for match in re.finditer(_TERMINATOR_CLASS + r"(?:[\"'”)]*)", text[start:end]):
        boundary = start + match.end()
        if keep_list_markers:
            window_start = max(0, start + match.start() - 4)
            marker = _LIST_MARKER_END.search(text[window_start:start + match.start() + 1])
            if marker is not None:
                # Not a sentence end; the start of the item's own line is a
                # clean place for the token cap to cut a list longer than one
                # chunk (review 2026-11-19), never inside a word.
                line_start = window_start + marker.start() + 1
                if text[line_start - 1] == "\n" and line_start > start:
                    candidate = line_start
                continue
        # Do not treat `3.5` (or any punctuation followed by a non-space)
        # as a sentence end. Check the full source, not a truncated prefix.
        if boundary < len(text) and not text[boundary].isspace():
            continue
        while boundary < end and text[boundary].isspace():
            boundary += 1
        candidate = boundary
    return candidate


def _source_spans(start: int, end: int, pages: Sequence[tuple[int, int, int | None]]) -> list[dict[str, int | None]]:
    return [
        {"page": page, "start": max(start, page_start), "end": min(end, page_end)}
        for page_start, page_end, page in pages
        if max(start, page_start) < min(end, page_end)
    ]
