"""Authorized library retrieval, prompt assembly, and citation validation.

This module is deliberately pure from Raven, HTTP, and provider concerns.  A
native job adapter supplies a server-verified actor and a revision-bound source
selection; this module copies authorized Qdrant hits while their SQL leases are
held, releases those leases, and returns immutable prompt/citation data.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from hashlib import sha256
from math import exp, isfinite
import json
import os
import re
from time import monotonic
from typing import Callable, Iterable, Literal, Mapping, Protocol, Sequence, TypeAlias
from uuid import UUID, uuid4

from scr.observability import log_metric
from scr.trace_export import (
    NeighborMergeFact,
    RerankCandidateFact,
    RetrievalTraceFacts,
    SearchCandidateFact,
)
from scr.shared.lms_access import lms_groups_from_sources
from scr.shared import job_attempt_memo
from scr.shared.job_attempt_memo import JobAttemptMemoSettings
from scr.shared.prompts import answer as answer_prompts, outside as outside_prompts, plan as plan_prompts, render
from scr.shared.prompts.settings import PromptSystem, PromptSystemSettings
from scr.prompt_budget import (
    CONSERVATIVE_TOKEN_COUNTER,
    ChatTemplateTokenCounter,
    ConservativeUtf8TokenCounter,
    MAX_ANSWER_TOKENS,
    MAX_SERVING_CONTEXT_TOKENS,
    MAX_TEMPLATE_OVERHEAD_TOKENS,
    MIN_SERVING_CONTEXT_TOKENS,
    SERVING_CONTEXT_TOKENS,
    TEMPLATE_OVERHEAD_TOKENS,
    TokenCounter,
    check_prompt_fits_serving_window,
    prompt_envelope_tokens,
)

from .contracts import LMS_RESOURCE_COMPONENTS, LibraryAccessDenied, LibraryConflict
from scr.DB.schemas.native_library import (
    CITED_SOURCES_HEADER,
    OUTSIDE_SOURCES_DECLARATIONS,
    GENERAL_KNOWLEDGE_FOOTERS,
    OUTSIDE_SOURCES_FOOTERS,
    OUTSIDE_SOURCES_SEPARATOR,
    NativeLibrarySelection,
    append_cited_sources_block,
    strip_cited_sources_block,
    strip_outside_sources_declarations,
    strip_trailing_sources_lines,
)
from .management import LibrarySearchCandidate
from scr.shared.answer_quality import remove_presentation_marks
from scr.shared.citation_support import attribute_uncited_sentences, CitationSupportRecord, citation_pairs, score_citation_pairs
from scr.stores.library.near_duplicates import distinct, split_distinct
from scr.stores.library.source_filters import SourceFilterSettings, cap_per_resource, classify_chunk_text
from scr.shared.language import LANGUAGE_RULE_HEADER, language_rule as render_language_rule, latin_search_text, question_language
from .hybrid_qdrant import (
    HYBRID_INDEX_PROFILE,
    HYBRID_SCORE_BASES,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridFusedSearchHit,
)
from .qdrant import LibraryAdjacentChunk, SEARCH_PROFILE_LIVE, SEARCH_PROFILE_RECALL
from .source_spans import ChunkPageMetadata, SourceSpan, normalize_chunk_page_metadata, read_chunk_page_metadata


# The library serves one index profile, ``hybrid-v1`` (the dense-v1 path was
# removed in release track D1).  A hit keeps its raw dense and sparse scores
# apart from the fused ordering signal; none is coerced into another.
LibraryRetrievalHit: TypeAlias = HybridFusedSearchHit
_HYBRID_COLLECTIONS = {"public": HYBRID_UNIVERSITY_COLLECTION, "private": HYBRID_STUDENT_COLLECTION}


#: The sweep widths a *query* caller may select, mirroring
#: ``search_pipeline.SEARCH_PROFILES``.  Both tuples are built from the same two
#: constants in ``qdrant.py``, so neither can name a value the other does not;
#: a test pins them equal.  They are stated twice rather than imported from
#: ``search_pipeline`` on purpose: this module deliberately depends only on the
#: two store modules, and importing the search pipeline here would pull the
#: ingestion pipeline it reads point provenance from -- and with it the ingestion
#: graph and the Modal embedding providers -- into every process that merely
#: assembles a prompt.  ``neighbor`` is absent from both: adjacent-chunk
#: expansion is searched exactly and resolves its own profile inside the
#: store, so it is not a sweep a retrieval policy may ask for.
QUERY_SEARCH_PROFILES = (SEARCH_PROFILE_LIVE, SEARCH_PROFILE_RECALL)

_MAX_QUERY_CHARS = 2_000
#: How the reranker query is built from the student's turn (M9.7, MVP-2.3).
#: The cross-encoder reads the student's own words: the bare question, the
#: unlabelled explicit follow-up anchor before it, or a used rewrite -- never
#: the ``user:`` / ``prior_user_topic:`` role labels of the search query.  Raw
#: reranker scores depend on this text, so evaluation captures, reranker
#: calibration artifacts and the runtime policy receipt all bind this value.
RERANK_QUERY_CONSTRUCTION = "bare-question-v1"
#: The retrieval cycle (the user's decision, M13 T18, 2026-10-12): hybrid
#: search -> the best ``rerank_candidates`` (20) are scored by the reranker ->
#: only the best ``rerank_keep`` (8) are kept -> each of the first
#: ``neighbor_seeds`` (default: all kept) sources is widened with the chunk before and the
#: chunk after it in the same immutable extraction, merged into that source's
#: own text and label (small-to-big).  The student sees at most ``rerank_keep`` references.
#: ``RetrievalPostProcessingPolicy.from_environment`` reads the three numbers.
DEFAULT_RERANK_CANDIDATES = 20
# Harness² round 1 (2026-11-10, k8, measured on 211 gold cases): eight kept
# excerpts, not five -- recall 84.0% -> 87.8% (Sudanese 81 -> 88, English
# 76 -> 82, typos 59 -> 65), multi-part parts kept 86 -> 91.
DEFAULT_RERANK_KEEP = 8
#: Every kept source gets its neighbours unless the setting says otherwise.
DEFAULT_NEIGHBOR_SEEDS = DEFAULT_RERANK_KEEP
#: One chunk before and one after each seed; not configurable.
NEIGHBORS_PER_SEED = 2
#: How neighbour chunks reach the prompt, bound by the runtime policy receipt:
#: merged into the kept source's own text and label, never a source of their
#: own (the evaluation-gated "separate neighbour sources" mode is retired).
NEIGHBOR_CONTEXT_POLICY = "merged-into-source-v1"
#: The GPU reranker's own input ceiling (``QueryPathSettings.rerank_top_k_in``
#: defaults to 50) and the ``RetrievalPolicy.search_limit`` maximum.
MAX_RERANK_CANDIDATES = 50
#: The most ``RAVEN_LIBRARY_RERANK_CANDIDATES`` may configure.  Qdrant returns
#: at most 20 hits per selected version (``RetrievalPolicy.per_version_limit``
#: and the search pipelines cap it at 20), so a larger window could never be
#: filled when the student selected one file, and the runtime receipt would
#: state a window the reranker never received (T18 review).  Raise it only
#: together with the per-version cap.
MAX_CONFIGURED_RERANK_CANDIDATES = 20
RERANK_CANDIDATES_ENV = "RAVEN_LIBRARY_RERANK_CANDIDATES"
RERANK_KEEP_ENV = "RAVEN_LIBRARY_RERANK_KEEP"
NEIGHBOR_SEEDS_ENV = "RAVEN_LIBRARY_NEIGHBOR_SEEDS"
#: The relevance floor (owner, 2026-11-03): a reranked hit whose sigmoid
#: relevance is below it never reaches the prompt, so a question no excerpt
#: answers (an image, a greeting, a topic outside the library) goes to the
#: no-source path instead of carrying the five least-bad pages.  Measured on
#: the 2026-11-02/03 traces: matching excerpts 0.13-0.997, unrelated
#: 0.001-0.063.  ``0`` turns the floor off.
MIN_RERANK_RELEVANCE_ENV = "RAVEN_LIBRARY_MIN_RERANK_RELEVANCE"
DEFAULT_MIN_RERANK_RELEVANCE = 0.1
#: Harness² L9 (2026-11-10): two kept excerpts whose 5-word shingles overlap
#: at least this much are one excerpt (``near_duplicates``); ``off`` keeps all.
NEAR_DUPLICATE_THRESHOLD_ENV = "RAVEN_LIBRARY_NEAR_DUPLICATE_THRESHOLD"
DEFAULT_NEAR_DUPLICATE_THRESHOLD = 0.8
#: The ``reranker_calibration_version`` a policy carries when the floor comes
#: from the setting above, not from a hash-pinned calibration artifact.
MIN_RERANK_RELEVANCE_VERSION = "setting-min-relevance-v1"
#: A suffix of one chunk shorter than this that equals the next chunk's prefix
#: is treated as coincidence, not as the chunker's overlap.
_MIN_MERGE_OVERLAP_CHARS = 16
_MAX_SELECTIONS = 50
_CITATION = re.compile(r"\[S(\d+)\]")
# A bracket holding a list of plain labels, e.g. ``[S1, S2]``, ``[S1، S2]`` or
# ``[ S2 ]``.  Models emit these grouped forms often; ``_CITATION`` only sees
# the canonical ``[S1]``.  Every label inside must carry its ``S``: ``[S1, 2]``
# is not a label list.  A range such as ``[S2-S4]`` is deliberately not a label
# list either: in medical text ``S1``..``S5`` are also sacral roots and heart
# sounds, and ``S2-S4`` is exactly how that notation is written.
_GROUPED_CITATION = re.compile(r"\[\s*(S\d+(?:\s*[,،;؛]\s*S\d+)*)\s*\]")
_GROUPED_CITATION_ITEM = re.compile(r"S(\d+)")
# This version names the exact system contract assembled below.  Keep earlier
# values readable in persisted metadata; new source-grounded generations must
# record this value so evaluations never silently compare prompt revisions.
#
# v5 (M5.3, decision ق-ت): when the excerpts do not support an answer -- or no
# excerpt matched at all -- the model answers from general medical knowledge
# with no [S#] marker instead of asking for clarification, and the service, not
# the model, prefixes the fixed ``OUTSIDE_SOURCES_DECLARATIONS`` line.  One
# version names both the sourced prompt and ``build_outside_sources_prompt``.
#
# v6 (M13 T19): every source header shows the model what the student sees --
# ``book`` (the resource title, else the file name), ``lesson``, ``component``
# and human (1-based) ``pages``, or ``slides`` for a PPTX -- and no longer the
# opaque provenance (course/chapter refs, resource/version ids, chunk index,
# spans), which stays on ``LibrarySource`` for ``retrieval_results`` and the
# traces.  The model cites with [S#] only and never writes a page number: the
# server renders book and page from the metadata (T20).  Every v5 rule
# (``outside_sources``, the declaration) holds unchanged under v6.
#
# v7 (M13 F2): on v6 MedMo-8B wrote no [S#] in either in-source question of
# the T17 run (and 1 of 3 on v5 in T4), so a correct answer from the book was
# declared outside the sources.  The label had only ever reached the model as
# ``\"label\":\"S1\"`` inside a doubly escaped JSON header, and every ``[``
# in the user message is escaped, so ``[S1]`` never appeared next to a source.
# v7 opens every source with a plain label line the model can copy
# (``[S1] book "…" — lesson "…" — component … — pages 44``,
# ``render_source_prompt_header``), states the citation rule first and short,
# shows one format-only example, and repeats the rule in the current-question
# line, the last text before generation.  Every v5/v6 rule holds unchanged:
# uncited means ``outside_sources`` with the service's declaration, and the
# model never writes a page number.
# v8: document values/quoted identifiers need excerpt evidence. The worker
# additionally rejects unsupported cited literals before any source-text preview.
# v9 (owner, 2026-11-02): a detailed question got a partial answer, so the
# sourced answer is asked to cover every part of the question completely and
# in detail from the sources, instead of "directly and concisely".  Every
# citation and safety rule of v8 is unchanged, and the prompt is no longer
# trimmed: every selected source goes in whole, under its full header.
#: Sourced from ``scr/shared/prompts/answer.py`` (P1, 2026-11-02).
SOURCE_GROUNDED_PROMPT_VERSION = answer_prompts.VERSION
#: The longest display value (title or file name) a source may carry; the
#: library columns they come from are at most 512 characters.
_MAX_SOURCE_DISPLAY_CHARS = 512
#: Names the shape ``source_prompt_header`` renders; it is part of the prompt
#: contract digest, so a header change cannot reuse an evaluation label.
SOURCE_PROMPT_HEADER_SHAPE = "label-line-book-lesson-component-1based-pages-or-slides-v2"
#: Joins the parts of the v7 label line (``render_source_prompt_header``).
_SOURCE_HEADER_SEPARATOR = " — "
#: The citation reminder that ends the current-question line of a sourced
#: prompt (v7); the general-knowledge prompt carries none.
_CITE_REMINDER = answer_prompts.CITE_REMINDER
#: The most characters of one title the header shows; a longer one is cut and
#: ends in an ellipsis, so a long title cannot crowd the excerpt out of a
#: small serving window.
_MAX_HEADER_TITLE_CHARS = 160
#: A file whose loader stores one page per slide (M13 T19).  The page unit is
#: decided by the stored file's format, never by the LMS ``component``: a
#: lecture uploaded as PDF is ``component="slides"`` (plan T12) yet its pages
#: are PDF pages, which is what the student's viewer numbers.
_SLIDE_FILE_SUFFIXES: tuple[str, ...] = (".pptx", ".ppt")
#: LMS components that have no page (lesson bodies are HTML turned to text).
_PAGELESS_COMPONENTS: frozenset[str] = frozenset({"notes"})
#: Payload pages are zero-based; the header and the source line show this base.
_DISPLAY_PAGE_BASE = 1
#: The most labelled sources one prompt carries.  Retrieval already keeps at
#: most ``RetrievalPolicy.max_sources`` (itself at most 20); this is the same
#: ceiling restated where the labels are assigned.
_MAX_PROMPT_SOURCES = 20
#: The shortest answer reservation a prompt may be built for.
_MIN_ANSWER_TOKENS = 64
#: The most prior messages a prompt carries: the history's only bound.
_MAX_PROMPT_HISTORY_MESSAGES = 20
# The prompt-budget seam lives in ``scr.prompt_budget``, the single module that
# owns the serving window, the reserves, and the token counters.  These names
# are re-exported here because this module has always published them.
_CONSERVATIVE_COUNTER = CONSERVATIVE_TOKEN_COUNTER


class LibrarySearchManagement(Protocol):
    def acquire_search_candidates(
        self,
        *,
        actor,
        course_ref: str,
        holder: str,
        chapter_refs: frozenset[str],
        private_resource_ids: frozenset[UUID],
        lease_seconds: int = 180,
        public_resource_ids: frozenset[UUID] = frozenset(),
        lesson_refs: frozenset[str] = frozenset(),
    ) -> list[LibrarySearchCandidate]: ...

    def release_search_candidate(self, *, lease_id: UUID, holder: str) -> None: ...

    # Optional (B1): ``release_search_candidates(*, holder) -> int`` releases
    # every lease of one holder at once; ``search`` uses it when present.

    def get_search_capture_chunk_provenance(
        self,
        *,
        candidate: LibrarySearchCandidate,
        holder: str,
        chunk_indices: tuple[int, ...],
    ): ...


class LibrarySearchPort(Protocol):
    def search(
        self,
        *,
        query: str,
        candidates: Sequence[LibrarySearchCandidate],
        owner_user_id: str,
        deadline_seconds: float = 120,
        per_version_limit: int = 8,
        limit: int = 20,
    ) -> list[LibraryRetrievalHit]: ...


class LibraryRerankerPort(Protocol):
    """Score a bounded ordered list without deciding library authorization."""

    def score(self, query: str, documents: list[str]) -> list[float]: ...


class LibraryNeighborPort(Protocol):
    """Return manifest-adjacent chunks for already-authorized seed points.

    An implementation must return only physical points whose payload carries
    the same immutable ``extraction_manifest_digest`` as its seed and a
    contiguous ``chunk_index``.  The context boundary repeats those checks
    before a neighbor can enter a prompt.  The returned chunks are merged into their seed's
    text (M13 T18); they never become sources of their own.
    """

    def adjacent(
        self,
        *,
        seeds: Sequence["LibraryRetrievalHit"],
        candidates: Sequence["LibrarySearchCandidate"],
        owner_user_id: str,
        per_seed_limit: int,
    ) -> list[LibraryAdjacentChunk]: ...




@dataclass(frozen=True, slots=True)
class RetrievalPostProcessingPolicy:
    """Caps for optional reranking and immutable-manifest neighbor context.

    The reranker scores the first ``rerank_candidates`` authorized hits and
    keeps the best ``rerank_keep``; the raw vector provenance remains attached
    to each retained hit.  The first ``neighbor_seeds`` kept hits are widened
    with ``neighbors_per_seed`` adjacent chunks merged into their own text.
    """

    rerank_candidates: int = DEFAULT_RERANK_CANDIDATES
    rerank_keep: int = DEFAULT_RERANK_KEEP
    neighbor_seeds: int = DEFAULT_NEIGHBOR_SEEDS
    neighbors_per_seed: int = NEIGHBORS_PER_SEED
    #: ``None`` keeps every reranked hit up to ``rerank_keep``.
    min_relevance: float | None = DEFAULT_MIN_RERANK_RELEVANCE
    #: Harness² L9: a kept hit nearly identical to a better one is skipped and
    #: its slot goes to the next distinct hit; ``None`` turns this off.
    near_duplicate_threshold: float | None = DEFAULT_NEAR_DUPLICATE_THRESHOLD
    #: Plan 2026-11-19 evening, phase 2: a per-file cap and the chunk-shape filter
    #: (``RAVEN_LIBRARY_MAX_SOURCES_PER_RESOURCE``, ``RAVEN_LIBRARY_CHUNK_KIND_CLASSIFIER``),
    #: both off by default until measured.
    source_filters: SourceFilterSettings = SourceFilterSettings()

    def __post_init__(self) -> None:
        if self.near_duplicate_threshold is not None and (
            isinstance(self.near_duplicate_threshold, bool)
            or not isinstance(self.near_duplicate_threshold, (int, float))
            or not isfinite(float(self.near_duplicate_threshold))
            or not 0 < float(self.near_duplicate_threshold) <= 1
        ):
            raise LibraryConflict("library near-duplicate threshold is invalid")
        if self.min_relevance is not None and (
            isinstance(self.min_relevance, bool)
            or not isinstance(self.min_relevance, (int, float))
            or not isfinite(float(self.min_relevance))
            or not 0 < float(self.min_relevance) <= 1
        ):
            raise LibraryConflict("library rerank relevance floor is invalid")
        for value in (self.rerank_candidates, self.rerank_keep, self.neighbor_seeds, self.neighbors_per_seed):
            if not isinstance(value, int) or isinstance(value, bool):
                raise LibraryConflict("library retrieval post-processing policy is invalid")
        if not 1 <= self.rerank_candidates <= MAX_RERANK_CANDIDATES:
            raise LibraryConflict("library rerank candidate limit is invalid")
        if not 1 <= self.rerank_keep <= self.rerank_candidates:
            raise LibraryConflict("library rerank retained limit is invalid")
        # Only kept hits reach the prompt, so only they can be widened.
        if not 0 <= self.neighbor_seeds <= self.rerank_keep:
            raise LibraryConflict("library neighbor seed limit is invalid")
        if not 0 <= self.neighbors_per_seed <= 2:
            raise LibraryConflict("library neighbor limit is invalid")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "RetrievalPostProcessingPolicy":
        """Read the three retrieval-cycle numbers strictly, or refuse to start.

        ``RAVEN_LIBRARY_RERANK_CANDIDATES`` (default 20, 1..20, the
        per-version search cap; see ``MAX_CONFIGURED_RERANK_CANDIDATES``),
        ``RAVEN_LIBRARY_RERANK_KEEP`` (default 5, 1..candidates) and
        ``RAVEN_LIBRARY_NEIGHBOR_SEEDS`` (default: the resolved keep, 0..keep; 0 turns the
        neighbour merge off).  Unset or blank means the default.  Only ASCII
        digits are accepted, so ``+3``, ``3.0``, Arabic-Indic digits, ``1e1``
        and booleans are refused rather than coerced (the M4.10 parser).  A
        refusal names the variable and its bounds, never the value.
        """

        values = os.environ if environ is None else environ

        def _read(name: str, default: int, minimum: int, maximum: int) -> int:
            raw = values.get(name)
            if raw is None or not raw.strip():
                return default
            text = raw.strip()
            if not (text.isascii() and text.isdigit()) or not minimum <= int(text) <= maximum:
                raise ValueError(f"{name} must be an integer {minimum}..{maximum}")
            return int(text)

        candidates = _read(RERANK_CANDIDATES_ENV, DEFAULT_RERANK_CANDIDATES, 1, MAX_CONFIGURED_RERANK_CANDIDATES)
        keep = _read(RERANK_KEEP_ENV, min(DEFAULT_RERANK_KEEP, candidates), 1, candidates)
        seeds = _read(NEIGHBOR_SEEDS_ENV, keep, 0, keep)
        return cls(
            rerank_candidates=candidates, rerank_keep=keep, neighbor_seeds=seeds,
            min_relevance=_read_relevance_floor(values.get(MIN_RERANK_RELEVANCE_ENV)),
            near_duplicate_threshold=_read_near_duplicate_threshold(values.get(NEAR_DUPLICATE_THRESHOLD_ENV)),
            source_filters=SourceFilterSettings.from_environment(values),
        )

    def evidence(self) -> dict[str, int | float | None]:
        """The resolved numbers, for the runtime policy receipt."""

        return {
            "candidates": self.rerank_candidates,
            "keep": self.rerank_keep,
            "neighbor_seeds": self.neighbor_seeds,
            "neighbors_per_seed": self.neighbors_per_seed,
            "min_relevance": self.min_relevance,
            "near_duplicate_threshold": self.near_duplicate_threshold,
            **self.source_filters.evidence(),
        }


def _read_near_duplicate_threshold(raw: str | None) -> float | None:
    """``RAVEN_LIBRARY_NEAR_DUPLICATE_THRESHOLD``: blank is the default, ``off`` turns it off, else 0 < x <= 1."""

    if raw is None or not raw.strip():
        return DEFAULT_NEAR_DUPLICATE_THRESHOLD
    text = raw.strip().lower()
    if text == "off":
        return None
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"{NEAR_DUPLICATE_THRESHOLD_ENV} must be off or a number above 0 and at most 1") from None
    if not isfinite(value) or not 0 < value <= 1:
        raise ValueError(f"{NEAR_DUPLICATE_THRESHOLD_ENV} must be off or a number above 0 and at most 1")
    return value


def _read_relevance_floor(raw: str | None) -> float | None:
    """``RAVEN_LIBRARY_MIN_RERANK_RELEVANCE``: a plain decimal 0..1; ``0`` is off, unset the default."""

    if raw is None or not raw.strip():
        return DEFAULT_MIN_RERANK_RELEVANCE
    text = raw.strip()
    if re.fullmatch(r"(0|1)(\.[0-9]+)?|\.[0-9]+", text) is None or float(text) > 1:
        raise ValueError(f"{MIN_RERANK_RELEVANCE_ENV} must be a decimal from 0 to 1")
    return float(text) or None


@dataclass(frozen=True, slots=True)
class ExtraRetrievalQuery:
    """One more search of the same request (plan 2026-11-08 A7).

    ``search_text`` is searched, ``rerank_text`` reranks its hits, and its
    best ``keep`` authorized sources (``None``: all it kept) join the main ones.
    """

    search_text: str
    rerank_text: str
    keep: int | None = None

    def __post_init__(self) -> None:
        for text in (self.search_text, self.rerank_text):
            if not isinstance(text, str) or not text.strip() or len(text) > _MAX_QUERY_CHARS or "\x00" in text:
                raise LibraryConflict("library extra query is invalid")
        if self.keep is not None and (type(self.keep) is not int or not 1 <= self.keep <= _MAX_PROMPT_SOURCES):
            raise LibraryConflict("library extra query keep is invalid")


def _source_rank_score(source: "LibrarySource") -> float:
    """The score sources are ranked by across searches: reranker relevance, else the search's own."""

    for value in (source.reranker_score, source.fused_rank_score, source.score):
        if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(float(value)):
            return float(value)
    return float("-inf")


def union_ranked_sources(
    main: Sequence["LibrarySource"], extras: Sequence[Sequence["LibrarySource"]], *, cap: int | None,
    near_duplicate_threshold: float | None = None, max_per_resource: int | None = None,
    min_relevance: float | None = None,
) -> tuple["LibrarySource", ...]:
    """The main sources and each extra search's, one per point (the higher score kept), best first.

    Pure (plan 2026-11-08 A7).  Equal scores keep the main search's order
    first.  ``cap`` bounds the result; ``None`` keeps as many as the largest
    single list.
    """

    best: dict[UUID, tuple[float, int, "LibrarySource"]] = {}
    order = 0
    for group in (main, *extras):
        for source in group:
            score = _source_rank_score(source)
            current = best.get(source.point_id)
            if current is None or score > current[0]:
                best[source.point_id] = (score, current[1] if current is not None else order, source)
            order += 1
    ranked = sorted(best.values(), key=lambda item: (-item[0], item[1]))
    limit = cap if cap is not None else max((len(group) for group in (main, *extras)), default=0)
    # Plan 2026-11-19 phase 2.1: the per-file cap holds across searches too.
    capped = cap_per_resource(
        (source for _score, _order, source in ranked), resource_of=lambda source: source.resource_id,
        relevance_of=lambda source: source.reranker_relevance,
        max_per_resource=max_per_resource, min_relevance=min_relevance,
    )
    # Harness² L9: two searches (or two parts) that found the same text keep it once.
    return distinct(capped, text_of=lambda source: source.text, threshold=near_duplicate_threshold, limit=limit)


def source_origins(
    main: Sequence["LibrarySource"], extras: Sequence[Sequence["LibrarySource"]],
) -> dict[UUID, str]:
    """Which search decided each point: ``main`` or ``extra_<n>`` (plan 2026-11-19, 4.1).

    The same rule as :func:`union_ranked_sources`: the higher score wins, and
    an equal score keeps the earlier search.
    """

    best: dict[UUID, tuple[float, str]] = {}
    groups = (("main", main), *((f"extra_{index}", group) for index, group in enumerate(extras, start=1)))
    for name, group in groups:
        for source in group:
            score = _source_rank_score(source)
            current = best.get(source.point_id)
            if current is None or score > current[0]:
                best[source.point_id] = (score, name)
    return {point_id: name for point_id, (_score, name) in best.items()}


def sources_above_floor(
    sources: Sequence["LibrarySource"], *, min_relevance: float | None,
) -> tuple["LibrarySource", ...]:
    """Every source whose own reranker relevance reaches the floor (plan 2026-11-19, 4.1).

    Each search already applies the floor in ``_authorized_sources``; this is
    the invariant at the point where the searches meet, so a later change
    can never let a weaker excerpt reach the prompt unseen.  A source without
    a reranker score passes: no floor applies without a reranker.
    """

    if min_relevance is None:
        return tuple(sources)
    return tuple(
        source for source in sources
        if source.reranker_score is None or reranker_relevance_from_raw_score(source.reranker_score) >= min_relevance
    )


@dataclass(frozen=True, slots=True)
class PostProcessedSearchHits:
    """Raw vector scores plus optional rerank scores, never score replacement."""

    hits: tuple[LibraryRetrievalHit, ...]
    reranker_scores: Mapping[UUID, float]
    status: str
    # Exact bounded provider input before rerank_keep/prompt assembly. It is
    # ephemeral in-process state; only an explicit capture request projects it
    # into the retrieval decision, and normal decisions discard it.
    rerank_window: tuple[LibraryRetrievalHit, ...] = ()
    reranker_revision: str | None = None
    #: Harness² L9: hits skipped at the keep cut as near duplicates of a kept one.
    near_duplicate_ids: frozenset[UUID] = frozenset()
    # Manifest-proven adjacent chunks per seed point id (M13 T18).  They are
    # merged into the seed's own source text and label after authorization;
    # they never become prompt sources of their own.
    context_neighbors: Mapping[UUID, tuple[LibraryAdjacentChunk, ...]] = field(
        default_factory=dict
    )


class BoundedRetrievalPostProcessor:
    """Bounded rerank/neighbor enrichment after vector authorization.

    Reranker failures stop retrieval: authorized vector order alone is not a
    calibrated quality fallback. Neighbor failures retain the successfully
    ranked seeds without widening access. Historical fallback statuses remain
    readable, but new requests never silently bypass configured reranking.
    """

    def __init__(
        self,
        *,
        reranker: LibraryRerankerPort | None = None,
        neighbors: LibraryNeighborPort | None = None,
        policy: RetrievalPostProcessingPolicy | None = None,
    ) -> None:
        self._reranker = reranker
        self._neighbors = neighbors
        self._policy = policy or RetrievalPostProcessingPolicy()

    @property
    def rerank_candidate_limit(self) -> int:
        """``RAVEN_LIBRARY_RERANK_CANDIDATES``: how many hits the reranker scores."""

        return self._policy.rerank_candidates

    def process(
        self,
        *,
        query: str,
        hits: Sequence[LibraryRetrievalHit],
        candidates: Sequence["LibrarySearchCandidate"],
        owner_user_id: str,
        capture_retrieval: bool = False,
        defer_neighbors: bool = False,
        precomputed: object | None = None,
    ) -> PostProcessedSearchHits:
        """Rerank, then (unless ``defer_neighbors``) widen the first kept hits.

        ``precomputed`` (plan 2026-11-11 wave 2.2c) is this window's scores
        from one grouped request (:meth:`prescore`); everything after the
        scores -- validation, ordering, near duplicates, logs -- is the same.

        ``defer_neighbors=True`` returns before the neighbour lookup, so the
        retrieval service can call :meth:`widen` with the hits of the final
        authorized sources instead of the raw kept order.
        """

        ordered = self._without_unhelpful_shapes(tuple(hits))
        reranker_scores: dict[UUID, float] = {}
        rerank_window: tuple[LibraryRetrievalHit, ...] = ()
        status = "vector_baseline"
        if self._reranker is not None and ordered:
            rerank_started = monotonic()
            # ``retrieved_candidates`` is the pre-window count (taken from the
            # paused M4.10 branch, D8), so a log alone proves which window was
            # in force: the scored count is ``min(retrieved, window)``.
            log_metric(
                "stage_begin", stage="rerank", provider="gateway", model="bge-reranker-v2-m3",
                input_candidates=min(len(ordered), self._policy.rerank_candidates),
                retrieved_candidates=len(ordered),
            )
            try:
                rerank_window = ordered[: self._policy.rerank_candidates]
                if len({hit.id for hit in rerank_window}) != len(rerank_window):
                    raise ValueError("duplicate reranker candidate ID")
                documents = [_hit_text(item) for item in rerank_window]
                if precomputed is not None:
                    result = precomputed if capture_retrieval else None
                    scores = list(getattr(precomputed, "scores"))
                else:
                    score_with_provenance = getattr(self._reranker, "score_with_provenance", None)
                    result = score_with_provenance(query, documents) if capture_retrieval and callable(score_with_provenance) else None
                    scores = list(getattr(result, "scores")) if result is not None else self._reranker.score(query, documents)
                reranker_revision = getattr(result, "model_revision", None) if result is not None else None
                if (
                    not isinstance(scores, list)
                    or len(scores) != len(rerank_window)
                    or any(
                        not isinstance(score, (int, float))
                        or isinstance(score, bool)
                        or not isfinite(float(score))
                        for score in scores
                    )
                ):
                    raise ValueError("invalid reranker response")
                reranker_scores = {hit.id: float(score) for hit, score in zip(rerank_window, scores, strict=True)}
                # Preserve provider order for equal reranker scores.  Vector
                # score remains immutable provenance, not an overwritten rank.
                indexed = list(enumerate(rerank_window))
                reranked = tuple(
                    item for _index, item in sorted(indexed, key=lambda item: (-reranker_scores[item[1].id], item[0]))
                )
                # Plan 2026-11-19 phase 2.1: one file takes at most its cap of the
                # slots while other hits above the floor are left (off by default).
                reranked = cap_per_resource(
                    reranked, resource_of=lambda hit: hit.payload.get("resource_id"),
                    relevance_of=lambda hit: reranker_relevance_from_raw_score(reranker_scores[hit.id]),
                    max_per_resource=self._policy.source_filters.max_per_resource,
                    min_relevance=self._policy.min_relevance,
                )
                # Harness² L9: a near duplicate of a better hit gives its slot
                # to the next distinct one.
                ordered, near_duplicates = split_distinct(
                    reranked, text_of=_hit_text, threshold=self._policy.near_duplicate_threshold,
                    limit=self._policy.rerank_keep,
                )
                status = "reranked"
                log_metric(
                    "stage_end", stage="rerank", outcome="success", provider="gateway", model="bge-reranker-v2-m3",
                    duration_ms=max(0, int((monotonic() - rerank_started) * 1000)),
                    input_candidates=len(rerank_window), retrieved_candidates=len(ordered),
                )
            except Exception as error:
                log_metric(
                    "stage_failure", stage="rerank", outcome="failure", provider="gateway", model="bge-reranker-v2-m3",
                    duration_ms=max(0, int((monotonic() - rerank_started) * 1000)),
                    error_class=type(error).__name__, input_candidates=min(len(ordered), self._policy.rerank_candidates),
                )
                raise LibraryRetrievalUnavailable("library reranker unavailable") from None
        processed = PostProcessedSearchHits(
            tuple(ordered), reranker_scores, status, rerank_window,
            reranker_revision if 'reranker_revision' in locals() else None,
            near_duplicate_ids=frozenset(hit.id for hit in near_duplicates) if 'near_duplicates' in locals() else frozenset(),
        )
        if defer_neighbors:
            return processed
        return self.widen(
            processed, seeds=ordered, candidates=candidates, owner_user_id=owner_user_id,
        )

    def _without_unhelpful_shapes(self, hits: tuple[LibraryRetrievalHit, ...]) -> tuple[LibraryRetrievalHit, ...]:
        """Phase 2.2/2.4: drop reference lists and title-only LMS notes before the rerank window.

        Off unless ``RAVEN_LIBRARY_CHUNK_KIND_CLASSIFIER=on``; the count goes to the log.
        """

        settings = self._policy.source_filters
        if not settings.classify_chunks:
            return hits
        kept = tuple(
            hit for hit in hits
            if classify_chunk_text(
                str(hit.payload.get("text") or ""), source_component=hit.payload.get("component"), settings=settings,
                titles=(hit.payload.get("lesson_title"), hit.payload.get("course_title"),
                        hit.payload.get("resource_title")),
            ) is None
        )
        if len(kept) != len(hits):
            log_metric("retrieval_counts", stage="rerank", candidates_in=len(hits), kept=len(kept))
        return kept

    def prescore(self, requests: Sequence[tuple[str, Sequence[LibraryRetrievalHit]]]) -> list[object | None] | None:
        """Score every request's rerank window in one grouped call (wave 2.2c).

        Returns one result per request (``None`` for an empty window) for
        :meth:`process`'s ``precomputed``, or ``None`` when the reranker cannot
        group or the grouped call fails: :meth:`process` then reranks each
        request itself, exactly as before, and raises the same error.
        """

        score_groups = getattr(self._reranker, "score_groups", None)
        if self._reranker is None or not callable(score_groups):
            return None
        windows = [tuple(hits)[: self._policy.rerank_candidates] for _query, hits in requests]
        groups = [(query, [_hit_text(item) for item in window]) for (query, _hits), window in zip(requests, windows)]
        started = monotonic()
        try:
            results = score_groups(groups)
        except Exception as error:  # noqa: BLE001 - the per-request path decides the failure
            log_metric("stage_failure", stage="rerank_grouped", outcome="failure", provider="gateway",
                       model="bge-reranker-v2-m3", duration_ms=max(0, int((monotonic() - started) * 1000)),
                       error_class=type(error).__name__, count=len(groups))
            return None
        if not isinstance(results, list) or len(results) != len(groups):
            return None
        log_metric("stage_end", stage="rerank_grouped", outcome="success", provider="gateway",
                   model="bge-reranker-v2-m3", duration_ms=max(0, int((monotonic() - started) * 1000)),
                   count=len(groups))
        return [result if window else None for result, window in zip(results, windows)]

    def widen(
        self,
        processed: PostProcessedSearchHits,
        *,
        seeds: Sequence[LibraryRetrievalHit],
        candidates: Sequence["LibrarySearchCandidate"],
        owner_user_id: str,
    ) -> PostProcessedSearchHits:
        """Attach manifest-proven neighbours to the first ``neighbor_seeds`` seeds.

        The retrieval service passes the hits of the *final* authorized
        sources, in source order, after the relevance cutoff, deduplication
        and page diversity have run (T18 review), so every source that reaches
        the prompt among the first ``neighbor_seeds`` is the one widened.  A
        neighbour failure keeps the sources unwidened and records a fallback
        status; it never widens access.
        """

        status = processed.status
        context_neighbors: dict[UUID, tuple[LibraryAdjacentChunk, ...]] = {}
        seeds = tuple(seeds)[: self._policy.neighbor_seeds]
        if (
            self._neighbors is not None
            and seeds
            # A seed's neighbours are a filtered read of its own hybrid
            # collection and need no query vector.
            and self._policy.neighbors_per_seed
        ):
            neighbor_started = monotonic()
            log_metric("stage_begin", stage="neighbor_lookup", provider="qdrant", input_candidates=len(seeds))
            try:
                neighbor_hits = self._neighbors.adjacent(
                    seeds=seeds,
                    candidates=candidates,
                    owner_user_id=owner_user_id,
                    per_seed_limit=self._policy.neighbors_per_seed,
                )
                maximum = len(seeds) * self._policy.neighbors_per_seed
                if not isinstance(neighbor_hits, list) or len(neighbor_hits) > maximum:
                    raise ValueError("invalid neighbor response")
                # Small-to-big (M13 T18): a proven neighbour is attached to
                # each seed it borders and later merged into that seed's own
                # text and label.  It is never a ranked hit of its own, so the
                # kept order and the source count stay exactly the reranker's.
                context_neighbors = _manifest_adjacent_neighbors(seeds=seeds, neighbors=neighbor_hits)
                status = (
                    "reranked_neighbors"
                    if status == "reranked"
                    else "reranker_fallback_neighbors"
                    if status == "reranker_fallback"
                    else "vector_neighbors"
                )
                log_metric(
                    "stage_end", stage="neighbor_lookup", outcome="success", provider="qdrant",
                    duration_ms=max(0, int((monotonic() - neighbor_started) * 1000)),
                    input_candidates=len(seeds), retrieved_candidates=len(neighbor_hits),
                )
            except Exception as error:
                context_neighbors = {}
                status = "neighbor_fallback" if status == "vector_baseline" else f"{status}_neighbor_fallback"
                log_metric(
                    "stage_failure", stage="neighbor_lookup", outcome="failure", provider="qdrant",
                    duration_ms=max(0, int((monotonic() - neighbor_started) * 1000)),
                    error_class=type(error).__name__,
                )
        return replace(processed, status=status, context_neighbors=context_neighbors)


class LibraryRetrievalUnavailable(RuntimeError):
    """A safe failure to surface without attempting an ungrounded model call."""


class NativeLibraryActorResolver(Protocol):
    """Refresh server-side library authority just before a native attempt."""

    def resolve_native_actor(
        self, *, owner_user_id: str, site: str, channel_id: str, course_ref: str
    ) -> object: ...


class NativeImageContextPolicy(Protocol):
    """Server-owned visual token bound from the deployed Gateway processor."""

    def reserve_visual_context(self, reference: object) -> int: ...


@dataclass(frozen=True, slots=True)
class PreparedNativeLibraryContext:
    """Copied, fenced retrieval data ready for a model-free/no-context branch.

    ``general_prompt`` (M5.3) is present only when retrieval found no context
    and no image was selected: the native worker answers that question once
    from general knowledge under the outside-sources declaration.
    ``no_context_answer`` and ``terminal_outcome`` keep their meaning for the
    evaluation harness, which still treats ``no_context`` as model-free.
    """

    decision: RetrievalDecision
    prompt: SourceGroundedPrompt | None
    no_context_answer: str | None
    query: str
    query_rewrite_status: str = "deterministic_baseline"
    terminal_outcome: str = "no_context"
    general_prompt: SourceGroundedPrompt | None = None


class NativeLibraryContextAssembler:
    """Revalidate authority and assemble a revision-bound native context.

    The resolver is deliberately called at worker execution, not only at
    acceptance.  Enrollment/role revocation therefore blocks an already
    queued selected-source job before any model request.
    """

    def __init__(
        self,
        *,
        actor_resolver: NativeLibraryActorResolver,
        retrieval: AuthorizedLibraryRetrievalService,
        policy: RetrievalPolicy | None = None,
        token_counter: TokenCounter = _CONSERVATIVE_COUNTER,
        image_context_policy: NativeImageContextPolicy | None = None,
        serving_context_tokens: int = SERVING_CONTEXT_TOKENS,
        max_answer_tokens: int = MAX_ANSWER_TOKENS,
        prompt_settings: PromptSystemSettings | None = None,
        citation_scorer: LibraryRerankerPort | None = None,
    ) -> None:
        self._actor_resolver = actor_resolver
        self._retrieval = retrieval
        # Plan 2026-11-08 A6: the reranker that scores cited sentences against
        # their sources (record only); ``None`` records ``unavailable``.
        self._citation_scorer = citation_scorer
        self._policy = policy or RetrievalPolicy()
        self._token_counter = token_counter
        self._image_context_policy = image_context_policy
        # ``RAVEN_PROMPT_SYSTEM`` (2026-11-02), read once by the composition
        # root: which prompt system builds the answer prompts.
        self._prompt_settings = prompt_settings if prompt_settings is not None else PromptSystemSettings()
        if not isinstance(self._prompt_settings, PromptSystemSettings):
            raise LibraryConflict("prompt system settings are invalid")
        if not isinstance(serving_context_tokens, int) or not MIN_SERVING_CONTEXT_TOKENS <= serving_context_tokens <= MAX_SERVING_CONTEXT_TOKENS:
            raise LibraryConflict("serving context budget is invalid")
        if not isinstance(max_answer_tokens, int) or max_answer_tokens < _MIN_ANSWER_TOKENS:
            raise LibraryConflict("library answer token budget is invalid")
        if max_answer_tokens >= serving_context_tokens:
            raise LibraryConflict("library answer token budget exceeds serving context")
        self._serving_context_tokens = serving_context_tokens
        self._max_answer_tokens = max_answer_tokens

    def close(self) -> None:
        """Nothing to close: the assembler owns no transport (kept for its callers)."""

    def score_citation_support(
        self, *, answer: str, sources: Sequence[LibrarySource], cited_labels: Sequence[str],
        min_score: float, max_sentences: int,
    ) -> CitationSupportRecord:
        """Score the answer's cited sentences against their sources (plan 2026-11-08 A6).

        Record only: the caller never changes the answer because of it.  A
        blocking reranker call, so the dispatcher runs it in a worker thread
        under its own timeout.
        """

        if self._citation_scorer is None:
            return CitationSupportRecord(status="unavailable")
        return score_citation_pairs(
            citation_pairs(answer, tuple(cited_labels), max_sentences=max_sentences),
            {source.label: source.text for source in sources},
            score=self._citation_scorer.score, relevance=reranker_relevance_from_raw_score, min_score=min_score,
        )

    def attribute_citations(
        self, *, answer: str, sources: Sequence[LibrarySource], min_score: float, max_sentences: int,
    ) -> tuple[str, int]:
        """A reference for each uncited sentence a source supports (plan 2026-11-19, 4.5).

        A blocking reranker call per checked sentence, so the dispatcher runs it
        in a worker thread under its own timeout.  No scorer, no change.
        """

        if self._citation_scorer is None:
            return answer, 0
        return attribute_uncited_sentences(
            answer, {source.label: source.text for source in sources},
            score=self._citation_scorer.score, relevance=reranker_relevance_from_raw_score,
            min_score=min_score, max_sentences=max_sentences,
        )

    @property
    def prompt_settings(self) -> PromptSystemSettings:
        """The prompt system this assembler builds with (``RAVEN_PROMPT_SYSTEM``)."""

        return self._prompt_settings

    @property
    def course_catalog(self) -> object | None:
        """The composed actor resolver, when it also lists selectable courses.

        M13 T15: the dispatcher answers the student's course commands through
        the same fresh-identity resolver this assembler authorizes with, so the
        menu and the retrieval scope can never disagree about enrolment.
        """

        resolver = self._actor_resolver
        return resolver if callable(getattr(resolver, "selectable_courses", None)) else None

    @property
    def search_deadline_seconds(self) -> float:
        """Expose the configured query cap for a smaller job-local deadline."""

        return self._policy.search_deadline_seconds

    @property
    def prompt_token_counter(self) -> TokenCounter:
        """Return the one counter used for assembly and final dispatch guard."""

        return self._token_counter

    def preflight(self, *, owner_user_id: str, site: str, channel_id: str,
                  selection_json: str, selection_digest: str, selection_version: int) -> bool:
        """Fresh authority and metadata availability before any model readiness.

        No selection/result is cached: prepare and search revalidate afterwards.
        """
        selection = NativeLibrarySelection.from_canonical_json(selection_json)
        if selection.digest != selection_digest or type(selection_version) is not int or selection_version < 1:
            raise LibraryRetrievalUnavailable("native library selection binding is invalid")
        available = False
        for entry in selection.course_entries:
            actor = self._actor_resolver.resolve_native_actor(owner_user_id=owner_user_id,
                site=site, channel_id=channel_id, course_ref=entry.course_ref)
            if getattr(actor, "owner_user_id", None) != owner_user_id or not actor.permits_course(entry.course_ref):
                raise LibraryAccessDenied("native library actor is not bound to the job owner")
            # Do not short-circuit: every selected course/resource must be valid.
            found = self._retrieval.has_search_candidates(actor=actor, entry=entry)
            available = found or available
        return available or bool(selection.images)

    def prepare(
        self,
        *,
        owner_user_id: str,
        site: str,
        channel_id: str,
        selection_json: str,
        selection_digest: str,
        selection_version: int,
        question: str,
        prior_messages: Sequence[tuple[str, str]],
        additional_system_instruction: str | None = None,
        search_deadline_seconds: float | None = None,
        capture_retrieval: bool = False,
        search_profile: str | None = None,
        follow_up: bool = False,
        search_query: str | None = None,
        search_query_source: str = "question",
        sub_queries: Sequence[str] = (),
        sub_question_keep: int = 2,
        decomposed_keep_max: int = 8,
        answer_language: str | None = None,
        include_page_kinds: tuple[str, ...] = (),
        document_overview_sources: int = 0,
    ) -> PreparedNativeLibraryContext:
        """Assemble one native context; ``search_profile`` widens the sweep.

        Plan 2026-11-08 A7: ``search_query`` is the turn analysis's English
        query, used per ``search_query_source`` (``question``: unused, the
        default; ``rewrite``: it searches and reranks; ``both``: it is a second
        search beside the question's).  ``sub_queries`` (a decomposed question,
        off unless enabled) are each searched with ``sub_question_keep``
        sources, the union capped at ``decomposed_keep_max``.  An unusable
        rewrite falls back to the question (``rewrite_fallback``).

        ``search_profile`` is a per-call override of the policy field for the
        same reason the field defaults to ``live``: this assembler instance is
        built once by ``compose_native_library_context`` and handed to *both*
        the student chat job runner and the isolated evaluation runtime.  A
        construction-time ``recall`` would therefore widen every student
        search.  ``None`` means "keep the policy", so a caller that does not
        opt in — the student job runner — cannot reach the recall sweep.
        """
        # Checked first, before the selection is even parsed, so an unknown or
        # non-query profile cannot reach an actor resolution, a lease, a query
        # embedding or a Qdrant read.
        if search_profile is not None and search_profile not in QUERY_SEARCH_PROFILES:
            raise LibraryConflict("library search profile is invalid")
        selection = NativeLibrarySelection.from_canonical_json(selection_json)
        if selection.digest != selection_digest:
            raise LibraryRetrievalUnavailable("native library selection digest is invalid")
        if not isinstance(selection_version, int) or selection_version < 1:
            raise LibraryRetrievalUnavailable("native library selection version is invalid")
        # Validate the visual budget before retrieval.  That also fences the
        # image-only/no-text branch, which otherwise would reach MedMo without
        # a processor-derived context bound.
        image_context_reserve = self._verified_image_context_reserve(selection)
        actor = None
        for entry in selection.course_entries:
            resolved = self._actor_resolver.resolve_native_actor(
                owner_user_id=owner_user_id, site=site, channel_id=channel_id,
                course_ref=entry.course_ref,
            )
            if getattr(resolved, "owner_user_id", None) != owner_user_id:
                raise LibraryAccessDenied("native library actor is not bound to the job owner")
            if actor is None:
                actor = resolved
        if actor is None:
            raise LibraryAccessDenied("native library actor is invalid")
        # 2026-11-05 (plan A): the fixed "ما خطواته" pattern route is gone; an
        # unclear message is routed by the turn analysis before retrieval.
        availability = tuple(
            self._retrieval.has_search_candidates(actor=actor, entry=entry) for entry in selection.course_entries)
        available = any(availability) or bool(selection.images)
        if not available:
            query = build_native_retrieval_query(question=question, prior_messages=prior_messages, follow_up=follow_up)
            return PreparedNativeLibraryContext(
                decision=RetrievalDecision(
                    selection=LibrarySelection(
                        course_ref="" if selection.course_selections else selection.course_ref,
                        chapter_refs=frozenset() if selection.course_selections else frozenset(selection.chapter_refs),
                        private_resource_ids=frozenset() if selection.course_selections else frozenset(UUID(value) for value in selection.private_resource_ids),
                        course_selections=tuple(LibraryCourseSelection(
                            course_ref=entry.course_ref, chapter_refs=frozenset(entry.chapter_refs),
                            private_resource_ids=frozenset(UUID(value) for value in entry.private_resource_ids),
                            public_resource_ids=frozenset(UUID(value) for value in entry.public_resource_ids),
                            lesson_refs=frozenset(entry.lesson_refs),
                        ) for entry in selection.course_selections),
                    ),
                    sources=(), threshold_status="not_applicable", no_context=True,
                    post_processing_status="not_applicable",
                ), prompt=None, no_context_answer=no_context_response(language=question_language(question)), query=query,
                terminal_outcome="no_context",
                general_prompt=(build_outside_sources_prompt(
                    question=question, prior_messages=prior_messages,
                    max_answer_tokens=self._max_answer_tokens,
                    serving_context_tokens=self._serving_context_tokens,
                    token_counter=self._token_counter,
                    additional_system_instruction=additional_system_instruction,
                    prompt_system=self._prompt_settings.system,
                    service_lead=self._prompt_settings.no_match_lead_line,
                    **({"answer_language": answer_language} if answer_language is not None else {}),
                ) if not selection.images else None),
            )
        # The model query rewrite was removed (owner, 2026-11-02): the search
        # always uses the deterministic query, recorded as such.
        query = build_native_retrieval_query(question=question, prior_messages=prior_messages, follow_up=follow_up)
        query_rewrite_status = "deterministic_baseline"
        # The search keeps its labelled query; the reranker reads the
        # student's own words.
        rerank_query = build_native_rerank_query(question=question, prior_messages=prior_messages, follow_up=follow_up)
        # Plan 2026-11-08 A7: the turn analysis's English query and sub-questions.
        query, rerank_query, query_rewrite_status, extra_queries, union_cap = _turn_search_plan(
            question=question, prior_messages=prior_messages, query=query, rerank_query=rerank_query,
            search_query=search_query, search_query_source=search_query_source, sub_queries=sub_queries,
            sub_question_keep=sub_question_keep, decomposed_keep_max=decomposed_keep_max,
        )
        effective_policy = self._policy
        if search_deadline_seconds is not None:
            if (
                not isinstance(search_deadline_seconds, (int, float))
                or isinstance(search_deadline_seconds, bool)
                or not isfinite(float(search_deadline_seconds))
                or not 0 < float(search_deadline_seconds) <= self._policy.search_deadline_seconds
            ):
                raise LibraryConflict("library retrieval deadline is invalid")
            effective_policy = replace(
                effective_policy, search_deadline_seconds=float(search_deadline_seconds)
            )
        if search_profile is not None:
            effective_policy = replace(effective_policy, search_profile=search_profile)
        if include_page_kinds:
            # L7 (2026-11-10): a whole-document question reads its table of contents.
            effective_policy = replace(effective_policy, include_page_kinds=tuple(include_page_kinds))
        if document_overview_sources:
            # L7 root fix (2026-11-19): see ``RetrievalPolicy.document_overview_sources``.
            effective_policy = replace(effective_policy, document_overview_sources=int(document_overview_sources))
        decision = self._retrieval.retrieve(
            actor=actor,
            selection=LibrarySelection(
                course_ref="" if selection.course_selections else selection.course_ref,
                chapter_refs=frozenset() if selection.course_selections else frozenset(selection.chapter_refs),
                private_resource_ids=frozenset() if selection.course_selections else frozenset(UUID(value) for value in selection.private_resource_ids),
                course_selections=tuple(LibraryCourseSelection(
                    course_ref=entry.course_ref, chapter_refs=frozenset(entry.chapter_refs),
                    private_resource_ids=frozenset(UUID(value) for value in entry.private_resource_ids),
                    public_resource_ids=frozenset(UUID(value) for value in entry.public_resource_ids),
                            lesson_refs=frozenset(entry.lesson_refs),
                ) for entry in selection.course_selections),
            ),
            query=query,
            policy=effective_policy,
            capture_retrieval=capture_retrieval,
            rerank_query=rerank_query,
            **({"native_lesson_authorizer": self._actor_resolver.authorize_native_lms_candidates}
               if callable(getattr(self._actor_resolver, "authorize_native_lms_candidates", None)) else {}),
            # Named only when used, so a retrieval port that predates A7 is unchanged.
            **({"extra_queries": extra_queries, "union_cap": union_cap} if extra_queries else {}),
        )
        if decision.no_context:
            # The general-knowledge prompt is built only for a text question:
            # an image with no source keeps its limited visual-observation
            # path, which never offers medical interpretation.
            general_prompt = None if selection.images else build_outside_sources_prompt(
                question=question,
                prior_messages=prior_messages,
                max_answer_tokens=self._max_answer_tokens,
                serving_context_tokens=self._serving_context_tokens,
                token_counter=self._token_counter,
                additional_system_instruction=additional_system_instruction,
                prompt_system=self._prompt_settings.system,
                service_lead=self._prompt_settings.no_match_lead_line,
                **({"answer_language": answer_language} if answer_language is not None else {}),
            )
            return PreparedNativeLibraryContext(
                decision=decision,
                prompt=None,
                no_context_answer=no_context_response(language=question_language(question)),
                query=query,
                query_rewrite_status=query_rewrite_status,
                general_prompt=general_prompt,
            )
        # A verified image consumes model context even though its bytes must
        # never be copied into this durable text-only selection.  Its bound
        # comes from the same decoded/processor path that the Gateway uses;
        # never infer one from compressed byte size alone.
        prompt = build_source_grounded_prompt(
            question=question,
            decision=decision,
            prior_messages=prior_messages,
            max_answer_tokens=self._max_answer_tokens,
            serving_context_tokens=self._serving_context_tokens,
            image_reserve_tokens=image_context_reserve,
            token_counter=self._token_counter,
            additional_system_instruction=additional_system_instruction,
            has_image=bool(selection.images),
            prompt_system=self._prompt_settings.system,
            # Plan 2026-11-08 A8: the English draft of an Arabic question.
            **({"answer_language": answer_language} if answer_language is not None else {}),
        )
        return PreparedNativeLibraryContext(
            decision=decision,
            prompt=prompt,
            no_context_answer=None,
            query=query,
            query_rewrite_status=query_rewrite_status,
        )

    def _verified_image_context_reserve(self, selection: NativeLibrarySelection) -> int:
        """Return an authoritative visual-token reserve or fail closed.

        The durable attachment reference intentionally contains no bytes.  A
        compressed-size allowance would undercount a high-resolution image, so
        a worker accepts images only after the bridge/Gateway contract supplies
        a server-calculated reserve from its decoded processor limits.
        """

        if not selection.images:
            return 0
        if self._image_context_policy is None:
            raise LibraryRetrievalUnavailable("native image context budget is unavailable")
        try:
            # One full reserve per image (2026-11-03: up to MAX_QUESTION_IMAGES;
            # the selection schema bounds the count).
            reserve = sum(self._image_context_policy.reserve_visual_context(image) for image in selection.images)
        except Exception as error:
            raise LibraryRetrievalUnavailable("native image context budget is unavailable") from error
        if (
            isinstance(reserve, bool)
            or not isinstance(reserve, int)
            or not 1 <= reserve < self._serving_context_tokens - self._max_answer_tokens
        ):
            raise LibraryRetrievalUnavailable("native image context budget is unavailable")
        return reserve


@dataclass(frozen=True, slots=True)
class LibraryCourseSelection:
    course_ref: str
    chapter_refs: frozenset[str] = frozenset()
    private_resource_ids: frozenset[UUID] = frozenset()
    # M13 T20: published books chosen by id (``/كتب``).
    public_resource_ids: frozenset[UUID] = frozenset()
    lesson_refs: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.course_ref, str) or not self.course_ref.strip() or len(self.course_ref) > 255:
            raise LibraryConflict("library course selection is invalid")
        if (
            len(self.lesson_refs) > _MAX_SELECTIONS
            or len(self.chapter_refs) > _MAX_SELECTIONS
            or len(self.private_resource_ids) > _MAX_SELECTIONS
            or len(self.public_resource_ids) > _MAX_SELECTIONS
        ):
            raise LibraryConflict("library source selection is too large")
        if any(not isinstance(value, str) or not value.strip() or len(value) > 255 for value in self.chapter_refs):
            raise LibraryConflict("library chapter selection is invalid")
        if any(not isinstance(value, str) or not value.strip() or len(value) > 255 for value in self.lesson_refs):
            raise LibraryConflict("library lesson selection is invalid")
        if any(not isinstance(value, UUID) for value in self.private_resource_ids):
            raise LibraryConflict("library private source selection is invalid")
        if any(not isinstance(value, UUID) for value in self.public_resource_ids):
            raise LibraryConflict("library public source selection is invalid")


@dataclass(frozen=True, slots=True)
class LibrarySelection:
    """Server-validated per-question source choice, bound by the caller to a job."""

    course_ref: str
    chapter_refs: frozenset[str] = frozenset()
    private_resource_ids: frozenset[UUID] = frozenset()
    course_selections: tuple[LibraryCourseSelection, ...] = ()

    def __post_init__(self) -> None:
        if self.course_selections:
            if not 1 <= len(self.course_selections) <= 8 or not all(isinstance(item, LibraryCourseSelection) for item in self.course_selections):
                raise LibraryConflict("library multi-course selection is invalid")
            if self.chapter_refs or self.private_resource_ids or self.course_ref:
                raise LibraryConflict("library multi-course selection has legacy fields")
            ordered = tuple(sorted(self.course_selections, key=lambda item: item.course_ref))
            if len({item.course_ref for item in ordered}) != len(ordered):
                raise LibraryConflict("library multi-course selection repeats a course")
            object.__setattr__(self, "course_selections", ordered)
        else:
            LibraryCourseSelection(self.course_ref, self.chapter_refs, self.private_resource_ids)

    @property
    def course_entries(self) -> tuple[LibraryCourseSelection, ...]:
        return self.course_selections or (LibraryCourseSelection(self.course_ref, self.chapter_refs, self.private_resource_ids),)


@dataclass(frozen=True, slots=True)
class RetrievalPolicy:
    """An explicit retrieval policy; no score cutoff is invented before calibration.

    There is no token budget (owner, 2026-11-02): every kept source and its
    neighbours are copied whole; ``max_sources`` alone bounds the count.
    """

    max_sources: int = 8
    min_reranker_relevance: float | None = None
    reranker_calibration_version: str | None = None
    per_version_limit: int = 8
    search_limit: int = 50
    # The vector phase receives an explicit portion of the end-to-end
    # retrieval budget.  Optional post-processing reserves its own bounded
    # client timeout instead of extending a request after a full search wait.
    search_deadline_seconds: float = 120.0
    # The candidate lease protects only the local, server-authorized Qdrant
    # read while source text is copied into a fixed prompt.  The default keeps
    # the established API behavior; the explicit local query profile uses its
    # separately reviewed 720-second upper bound.
    lease_seconds: int = 180
    # Diversity is an evaluation-gated ordering policy.  It is deliberately
    # disabled by default: until a development comparison is frozen, vector
    # rank remains the sole selection order.  When enabled, excess chunks from
    # one immutable document page are deferred rather than discarded, so they
    # still fill context when no different page can contribute evidence.
    diversity_enabled: bool = False
    max_sources_per_page: int = 2
    # Which Qdrant sweep width the vector phase asks for.  It defaults to the
    # live profile because the *same* composed pipeline pair serves the student
    # chat job runner and the offline evaluation entrypoints: a policy that
    # defaulted to ``recall`` would widen every student search, which is the
    # opposite of the intent.  Only an explicitly isolated evaluation caller
    # names ``recall``; a student-facing policy never does.
    search_profile: str = SEARCH_PROFILE_LIVE
    #: L7 (2026-11-10): page kinds this one search reads although every other
    #: search leaves them out -- the table of contents of a whole-document
    #: question.  Empty for every ordinary search.
    include_page_kinds: tuple[str, ...] = ()
    #: L7 root fix (2026-11-19): a whole-document question about ONE file fills the
    #: remaining slots with that file's own search hits, spread over the file in
    #: reading order and taken through the same provenance checks, without the
    #: relevance floor (it judges a passage; an overview needs coverage).  ``0``
    #: (every ordinary search) changes nothing; a selection of several files is untouched.
    document_overview_sources: int = 0

    def __post_init__(self) -> None:
        if (
            isinstance(self.document_overview_sources, bool) or not isinstance(self.document_overview_sources, int)
            or not 0 <= self.document_overview_sources <= 20
        ):
            raise LibraryConflict("library document overview size is invalid")
        # A page-kind name (the library's own ``page_kind`` vocabulary is read
        # by the search, which a slice boundary keeps out of this module).
        if not isinstance(self.include_page_kinds, tuple) or any(
                not isinstance(kind, str) or not kind.isascii() or not kind.isalpha()
                for kind in self.include_page_kinds):
            raise LibraryConflict("library page-kind inclusion is invalid")
        if self.min_reranker_relevance is not None:
            value = self.min_reranker_relevance
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or not 0 <= value <= 1:
                raise LibraryConflict("library reranker relevance threshold is invalid")
            if not isinstance(self.reranker_calibration_version, str) or not self.reranker_calibration_version.strip() or len(self.reranker_calibration_version) > 128:
                raise LibraryConflict("library reranker threshold requires a calibration version")
        elif self.reranker_calibration_version is not None:
            raise LibraryConflict("library reranker calibration requires a threshold")
        if not 1 <= self.max_sources <= 20:
            raise LibraryConflict("library source limit is invalid")
        if not 1 <= self.per_version_limit <= 20 or not 1 <= self.search_limit <= 50:
            raise LibraryConflict("library search limit is invalid")
        if (
            not isinstance(self.search_deadline_seconds, (int, float))
            or isinstance(self.search_deadline_seconds, bool)
            or not isfinite(float(self.search_deadline_seconds))
            or not 1 <= float(self.search_deadline_seconds) <= 120
        ):
            raise LibraryConflict("library search deadline is invalid")
        if (
            not isinstance(self.lease_seconds, int)
            or isinstance(self.lease_seconds, bool)
            or not 1 <= self.lease_seconds <= 720
        ):
            raise LibraryConflict("library search lease duration is invalid")
        if not isinstance(self.diversity_enabled, bool):
            raise LibraryConflict("library diversity policy is invalid")
        if not isinstance(self.max_sources_per_page, int) or isinstance(self.max_sources_per_page, bool) or not 1 <= self.max_sources_per_page <= 20:
            raise LibraryConflict("library page diversity limit is invalid")
        # Refused here, at policy construction, so an unknown or non-query
        # profile cannot reach a lease acquisition, a query embedding or a
        # Qdrant read. The pipeline revalidates at its own seam; neither check
        # is redundant, because a policy may be built long before a search.
        if self.search_profile not in QUERY_SEARCH_PROFILES:
            raise LibraryConflict("library search profile is invalid")


@dataclass(frozen=True, slots=True)
class LibrarySource:
    label: str
    resource_id: UUID
    version_id: UUID
    course_ref: str
    chapter_ref: str | None
    scope: str
    owner_user_id: str | None
    # The physical Qdrant point and collection are copied while the SQL
    # search lease is held.  They are provenance, not access evidence.
    point_id: UUID
    collection_name: str
    chunk_index: int
    page: int | None
    # ``score`` carries only the raw dense cosine.  It is absent for a
    # sparse-only hybrid result; RRF order is recorded separately and must
    # never be misrepresented as a vector score.
    score: float | None
    text: str
    # The provider's raw logit remains the durable reranker provenance.  This
    # normalized display value is a sigmoid-derived relevance score, never a
    # calibrated probability or an admission threshold.
    reranker_score: float | None = None
    reranker_relevance: float | None = None
    reranker_relevance_transform: Literal["sigmoid-v1"] | None = None
    sparse_score: float | None = None
    fused_rank_score: float | None = None
    # ``raw_dense_cosine`` / ``qdrant-v1`` describe historical dense-v1 rows
    # only (readable, never produced since release track D1).
    score_basis: Literal["raw_dense_cosine", "rrf-v1", "weighted-v1"] = "raw_dense_cosine"
    collection_policy_version: Literal["qdrant-v1", "hybrid-v1"] = "qdrant-v1"
    # ``text_digest`` stays the digest of the kept chunk itself (the seed), the
    # physical point the reranker scored, even when ``text`` also carries its
    # merged neighbours.
    text_digest: str = ""
    pages: tuple[int, ...] | None = None
    source_spans: tuple[SourceSpan, ...] = ()
    # Small-to-big (M13 T18): the chunks whose text ``text`` carries, in
    # manifest order, with their offsets in ``text``.  Empty for a source that
    # carries only its own chunk.  ``chunk_index`` and ``point_id`` remain the
    # kept (seed) chunk's; ``page``/``pages``/``source_spans`` cover them all.
    merged_parts: tuple["MergedChunkPart", ...] = ()
    # Display metadata from the Qdrant payload (M13 T19): the stored file name
    # and, from ``PAYLOAD_VERSION`` 2, the LMS titles and component.  ``None``
    # when the point predates the field.  They are shown to the model and the
    # student only; no filter, authorization or provenance check reads them.
    source_name: str | None = None
    resource_title: str | None = None
    lesson_title: str | None = None
    course_title: str | None = None
    chapter_title: str | None = None
    component: str | None = None
    # Original native IDs proved from SQL under the candidate lease; never display titles.
    native_lms_course_id: str | None = None
    native_lms_lesson_id: str | None = None

    def __post_init__(self) -> None:
        try:
            lms_groups_from_sources((self,))
        except ValueError as error:
            raise LibraryConflict("native LMS source provenance is invalid") from error
        for value in (self.source_name, self.resource_title, self.lesson_title, self.course_title, self.chapter_title):
            if value is not None and (
                not isinstance(value, str) or not value.strip() or len(value) > _MAX_SOURCE_DISPLAY_CHARS
            ):
                raise LibraryConflict("library source display metadata is invalid")
        if self.component is not None and self.component not in LMS_RESOURCE_COMPONENTS:
            raise LibraryConflict("library source display metadata is invalid")
        metadata = normalize_chunk_page_metadata(
            page=self.page, pages=self.pages, source_spans=self.source_spans,
        )
        object.__setattr__(self, "pages", metadata.pages)
        object.__setattr__(self, "source_spans", metadata.source_spans)
        if self.merged_parts and (
            sum(part.chunk_index == self.chunk_index for part in self.merged_parts) != 1
            or tuple(part.chunk_index for part in self.merged_parts)
            != tuple(sorted({part.chunk_index for part in self.merged_parts}))
        ):
            raise LibraryConflict("library merged source context is invalid")

    @property
    def chunk_indexes(self) -> tuple[int, ...]:
        """Every immutable chunk index this source's text carries."""

        return tuple(part.chunk_index for part in self.merged_parts) or (self.chunk_index,)

    @property
    def seed_page(self) -> int | None:
        """The page of the kept (seed) chunk itself.

        ``page`` covers every merged chunk and is ``None`` when they span more
        than one page; chunk-level consumers (the evaluation hit and its frozen
        page anchor) need the seed's own page, which merging never changes.
        """

        for part in self.merged_parts:
            if part.chunk_index == self.chunk_index:
                return part.page
        return self.page


@dataclass(frozen=True, slots=True)
class MergedChunkPart:
    """One chunk inside a merged source: its index, offsets and page provenance."""

    chunk_index: int
    start: int
    end: int
    page: int | None
    pages: tuple[int, ...]
    source_spans: tuple[SourceSpan, ...] = ()


@dataclass(frozen=True, slots=True)
class RetrievalDecision:
    selection: LibrarySelection
    sources: tuple[LibrarySource, ...]
    threshold_status: str
    no_context: bool
    post_processing_status: str = "vector_baseline"
    # Evaluation-only opaque projection of the exact pre-rerank_keep window.
    # Normal requests leave this empty and never retain extra source text.
    capture_candidates: tuple["RetrievalCaptureCandidate", ...] = ()
    capture_query_sha256: str | None = None
    capture_embedding_revision: str | None = None
    capture_reranker_revision: str | None = None
    capture_status: str | None = None
    # The exact text the reranker scored (M9.7).  ``capture_query_sha256``
    # stays the search/embedding query; the two differ whenever the search
    # query carries role labels.
    capture_rerank_query_sha256: str | None = None
    # Tracing coverage (2026-11-01): every search candidate, what rerank and
    # source selection did with it, and each source's merged neighbours.  A
    # read-only projection of values this retrieval already held; ``None``
    # when it could not be built.  Never part of equality or ``repr``.
    trace_facts: RetrievalTraceFacts | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class RetrievalCaptureCandidate:
    """Opaque candidate identity bound to a live leased retained manifest."""

    point_id: UUID
    resource_id: UUID
    version_id: UUID
    chunk_index: int
    retrieval_rank: int
    extraction_manifest_sha256: str
    chunk_policy_sha256: str
    text_sha256: str
    raw_reranker_score: float


@dataclass(frozen=True, slots=True)
class ImageObservation:
    """A non-source observation that must never be represented as a citation."""

    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip() or len(self.text) > 4_000:
            raise LibraryConflict("image observation is invalid")


@dataclass(frozen=True, slots=True)
class SourceGroundedPrompt:
    """One answer prompt and what the worker needs to send and check it.

    ``prompt_version`` is the label the answer run records.  A v10 sourced
    prompt also carries ``plan_messages`` (call 1, the question plan) and
    ``question_tail``: the exact end of its user message (question and
    reminder), before which ``with_question_plan`` inserts the plan.
    """

    messages: tuple[tuple[str, str], ...]
    sources: tuple[LibrarySource, ...]
    max_answer_tokens: int
    language: str
    prompt_version: str = SOURCE_GROUNDED_PROMPT_VERSION
    plan_messages: tuple[tuple[str, str], ...] | None = None
    question_tail: str | None = None


@dataclass(frozen=True, slots=True)
class CitationValidation:
    cited_labels: tuple[str, ...]
    unknown_labels: tuple[str, ...]
    has_citation: bool


class AuthorizedLibraryRetrievalService:
    """Search only through actor-authorized, short-lived version leases."""

    def _memo_settings(self) -> JobAttemptMemoSettings:
        return getattr(self, "_attempt_memo", None) or JobAttemptMemoSettings()

    def has_search_candidates(self, *, actor, entry) -> bool:
        # Plan 2026-11-23, Part 3 (أ)3: the preflight and the preparation of one
        # attempt ask the same question; the second reuses the first answer
        # (``RAVEN_JOB_ATTEMPT_MEMO_SECONDS``).  The search itself re-reads its
        # leases, so a source withdrawn in between is still left out.
        key = (getattr(actor, "owner_user_id", None), getattr(actor, "identity_epoch", None),
               entry.course_ref, tuple(sorted(entry.chapter_refs)), tuple(sorted(entry.lesson_refs)),
               tuple(sorted(entry.private_resource_ids)), tuple(sorted(entry.public_resource_ids)))
        known, found = job_attempt_memo.recall("library_has_candidates", key, self._memo_settings())
        if known:
            return found
        found = self._management.has_search_candidates(actor=actor, course_ref=entry.course_ref,
            chapter_refs=frozenset(entry.chapter_refs), lesson_refs=frozenset(entry.lesson_refs),
            private_resource_ids=frozenset(UUID(value) for value in entry.private_resource_ids),
            public_resource_ids=frozenset(UUID(value) for value in entry.public_resource_ids))
        job_attempt_memo.remember("library_has_candidates", key, found, self._memo_settings())
        return found

    def __init__(
        self,
        *,
        management: LibrarySearchManagement,
        search: LibrarySearchPort,
        post_processor: BoundedRetrievalPostProcessor | None = None,
        batched: bool = False,
        attempt_memo: JobAttemptMemoSettings | None = None,
    ) -> None:
        """``batched`` (``RAVEN_LIBRARY_BATCHED_RETRIEVAL``, plan 2026-11-11
        wave 2.2a/c): a question with extra queries (rewrite, sub-questions)
        embeds every search text in one request and reranks every window in
        one grouped request; ``False`` searches and reranks them one by one."""
        self._management = management
        self._search = search
        self._post_processor = post_processor
        self._batched = bool(batched)
        self._attempt_memo = attempt_memo if attempt_memo is not None else JobAttemptMemoSettings()

    def retrieve(
        self,
        *,
        actor,
        selection: LibrarySelection,
        query: str,
        policy: RetrievalPolicy | None = None,
        lease_seconds: int | None = None,
        holder: str | None = None,
        capture_retrieval: bool = False,
        rerank_query: str | None = None,
        native_lesson_authorizer: Callable[..., Sequence[LibrarySearchCandidate]] | None = None,
        extra_queries: Sequence["ExtraRetrievalQuery"] = (),
        union_cap: int | None = None,
    ) -> RetrievalDecision:
        """``rerank_query`` is the text the reranker scores; ``None`` reranks ``query``.

        The student path (``NativeLibraryContextAssembler.prepare``) always
        passes it explicitly, so the cross-encoder never reads search labels.

        ``extra_queries`` (plan 2026-11-08 A7: the English rewrite searched
        with the question, or the sub-questions of a decomposed question) are
        searched and reranked each on its own text under the same leases; the
        best ``keep`` of each join the main sources (``union_ranked_sources``),
        capped at ``union_cap``.  Empty: exactly the single search before A7.
        """
        policy = policy or RetrievalPolicy()
        if not isinstance(query, str) or not query.strip() or len(query) > _MAX_QUERY_CHARS:
            raise LibraryConflict("library retrieval query is invalid")
        if rerank_query is not None and (
            not isinstance(rerank_query, str) or not rerank_query.strip() or len(rerank_query) > _MAX_QUERY_CHARS
        ):
            raise LibraryConflict("library rerank query is invalid")
        rerank_text = (rerank_query if rerank_query is not None else query).strip()
        for extra in extra_queries:
            if not isinstance(extra, ExtraRetrievalQuery):
                raise LibraryConflict("library extra query is invalid")
        if union_cap is not None and (type(union_cap) is not int or not 1 <= union_cap <= _MAX_PROMPT_SOURCES):
            raise LibraryConflict("library union cap is invalid")
        effective_lease_seconds = policy.lease_seconds if lease_seconds is None else lease_seconds
        if (
            not isinstance(effective_lease_seconds, int)
            or isinstance(effective_lease_seconds, bool)
            or not 1 <= effective_lease_seconds <= 720
        ):
            raise LibraryConflict("library search lease duration is invalid")
        owner = getattr(actor, "owner_user_id", None)
        permits_course = getattr(actor, "permits_course", None)
        if not isinstance(owner, str) or not owner or not callable(permits_course):
            raise LibraryAccessDenied("library actor is invalid")
        # Management validates each resource, but it can return an empty list
        # for an unpublished/empty selection.  The course grant itself must
        # still be enforced before that empty response can be interpreted.
        if any(not permits_course(entry.course_ref) for entry in selection.course_entries):
            raise LibraryAccessDenied("course access is not verified")
        lease_holder = holder or str(uuid4())
        retrieval_started = monotonic()
        log_metric("stage_begin", stage="library_retrieval", provider="qdrant")
        candidates: list[LibrarySearchCandidate] = []
        leased_candidates: list[LibrarySearchCandidate] = []
        try:
            # Acquire all authorized selections before a single search. The
            # global search limit and postprocessor then apply to the union,
            # never as a hidden quota per course.
            for entry in selection.course_entries:
                # Books chosen by id (M13 T20) are named only when present, so
                # a management port that predates them keeps working for every
                # chapter or private selection.
                book_arguments = (
                    {"public_resource_ids": entry.public_resource_ids} if entry.public_resource_ids else {}
                )
                if entry.lesson_refs:
                    book_arguments["lesson_refs"] = entry.lesson_refs
                candidates.extend(self._management.acquire_search_candidates(
                    actor=actor, course_ref=entry.course_ref, holder=lease_holder,
                    chapter_refs=entry.chapter_refs, private_resource_ids=entry.private_resource_ids,
                    lease_seconds=effective_lease_seconds, **book_arguments,
                ))
            # ACL decisions precede the search boundary: unauthorized text must
            # never be copied from Qdrant, reranked or placed in a prompt.
            leased_candidates = list(candidates)
            native_candidates = [candidate for candidate in candidates if candidate.scope == "public" and (
                candidate.course_ref.startswith("lms-course/") or candidate.native_lms_course_id is not None
                or candidate.native_lms_lesson_id is not None)]
            if native_candidates:
                if native_lesson_authorizer is None:
                    raise LibraryAccessDenied("native LMS lesson authorization is unavailable")
                allowed = tuple(native_lesson_authorizer(owner_user_id=owner, candidates=tuple(native_candidates)))
                if any(candidate not in native_candidates for candidate in allowed):
                    raise LibraryRetrievalUnavailable("native LMS lesson authorization returned invalid candidates")
                candidates = [candidate for candidate in candidates if candidate not in native_candidates or candidate in allowed]
            search_kwargs = {
                "query": query.strip(),
                "candidates": candidates,
                "owner_user_id": owner,
                "deadline_seconds": float(policy.search_deadline_seconds),
                "per_version_limit": policy.per_version_limit,
                "limit": policy.search_limit,
            }
            # Named only when it is not the live default, exactly as
            # ``capture_provenance`` below is named only when it is wanted.
            # The omission is the safe direction: every verified search port
            # already defaults to ``live``, so a port that predates this
            # argument keeps the student sweep width instead of failing, and
            # no student-facing policy can put ``recall`` on the wire.
            if policy.search_profile != SEARCH_PROFILE_LIVE:
                search_kwargs["search_profile"] = policy.search_profile
            # L7: named only for a whole-document question, like the profile.
            if policy.include_page_kinds:
                search_kwargs["include_page_kinds"] = policy.include_page_kinds
            _require_hybrid_profile(candidates)
            embedding_revision: str | None = None
            active_search: LibrarySearchPort = self._search
            if capture_retrieval:
                search_kwargs["capture_provenance"] = True
            # ``HybridLibrarySearchPipeline`` exposes this richer in-process
            # result (the capture's embedding revision); other verified search
            # ports return plain hits.
            execute_with_vectors = getattr(active_search, "search_with_query_vectors", None)
            search_many = getattr(active_search, "search_many_with_query_vectors", None)
            batched = self._batched and bool(extra_queries) and callable(search_many)
            extra_hit_lists: list[tuple[HybridFusedSearchHit, ...]] | None = None
            if batched:
                executions = search_many(
                    queries=(search_kwargs["query"], *(extra.search_text for extra in extra_queries)),
                    **{key: value for key, value in search_kwargs.items() if key != "query"},
                )
                if not isinstance(executions, tuple) or len(executions) != 1 + len(extra_queries):
                    raise LibraryRetrievalUnavailable("hybrid library search execution is invalid")
                execution = executions[0]
                extra_hit_lists = [tuple(getattr(item, "fused_hits", ())) for item in executions[1:]]
            if batched or callable(execute_with_vectors):
                if not batched:
                    execution = execute_with_vectors(**search_kwargs)
                hits = getattr(execution, "fused_hits", None)
                if not isinstance(hits, tuple) or not all(isinstance(hit, HybridFusedSearchHit) for hit in hits):
                    raise LibraryRetrievalUnavailable("hybrid library search execution is invalid")
                candidate_revision = getattr(execution, "embedding_revision", None)
                if isinstance(candidate_revision, str):
                    embedding_revision = candidate_revision
            else:
                hits = active_search.search(**search_kwargs)
            if not isinstance(hits, (list, tuple)) or not all(isinstance(hit, HybridFusedSearchHit) for hit in hits):
                raise LibraryRetrievalUnavailable("library search execution is invalid")
            if native_candidates:
                # A search backend must not smuggle a disallowed version into
                # the reranker; validate the returned envelope before any
                # auxiliary provider can receive its text.
                _authorized_sources(hits=hits, candidates=candidates, selection=selection,
                    policy=policy, owner_user_id=owner, reranker_scores={}, capture_window=True)
            # The neighbour lookup is deferred until the final sources are
            # known (T18 review): the relevance cutoff, deduplication and page
            # diversity below can change which hits reach the prompt, and the
            # widened sources must be exactly those.
            widen = getattr(self._post_processor, "widen", None)
            prescored: list[object | None] | None = None
            if extra_hit_lists is not None and self._post_processor is not None:
                for extra_hits in extra_hit_lists:
                    if not all(isinstance(hit, HybridFusedSearchHit) for hit in extra_hits):
                        raise LibraryRetrievalUnavailable("library search execution is invalid")
                    if native_candidates:
                        _authorized_sources(hits=extra_hits, candidates=candidates, selection=selection,
                            policy=policy, owner_user_id=owner, reranker_scores={}, capture_window=True)
                prescore = getattr(self._post_processor, "prescore", None)
                if callable(prescore):
                    prescored = prescore([(rerank_text, hits), *(
                        (extra.rerank_text, extra_hits) for extra, extra_hits in zip(extra_queries, extra_hit_lists)
                    )])
            processed = (
                self._post_processor.process(
                    query=rerank_text, hits=hits, candidates=candidates, owner_user_id=owner,
                    capture_retrieval=capture_retrieval,
                    **({"defer_neighbors": True} if callable(widen) else {}),
                    **({"precomputed": prescored[0]} if prescored and prescored[0] is not None else {}),
                )
                if self._post_processor is not None
                else PostProcessedSearchHits(tuple(hits), {}, "vector_baseline")
            )
            sources = _authorized_sources(
                hits=(
                    _defer_concentrated_page_hits(
                        processed.hits, max_sources_per_page=policy.max_sources_per_page,
                    )
                    if policy.diversity_enabled
                    else processed.hits
                ),
                candidates=candidates,
                selection=selection,
                policy=policy,
                owner_user_id=owner,
                reranker_scores=processed.reranker_scores,
            )
            primary_sources = len(sources)
            extra_reranker_scores: list[Mapping[UUID, float]] = []
            decided_by: dict[UUID, str] = {source.point_id: "main" for source in sources}
            if extra_queries:
                extra_kwargs = {key: value for key, value in search_kwargs.items() if key != "capture_provenance"}
                extra_sources: list[tuple[LibrarySource, ...]] = []
                for position, extra in enumerate(extra_queries):
                    extra_hits = (
                        extra_hit_lists[position] if extra_hit_lists is not None
                        else active_search.search(**{**extra_kwargs, "query": extra.search_text})
                    )
                    if not isinstance(extra_hits, (list, tuple)) or not all(
                        isinstance(hit, HybridFusedSearchHit) for hit in extra_hits
                    ):
                        raise LibraryRetrievalUnavailable("library search execution is invalid")
                    extra_processed = (
                        self._post_processor.process(
                            query=extra.rerank_text, hits=extra_hits, candidates=candidates, owner_user_id=owner,
                            capture_retrieval=False,
                            **({"defer_neighbors": True} if callable(widen) else {}),
                            **({"precomputed": prescored[position + 1]}
                               if prescored and prescored[position + 1] is not None else {}),
                        )
                        if self._post_processor is not None
                        else PostProcessedSearchHits(tuple(extra_hits), {}, "vector_baseline")
                    )
                    kept = _authorized_sources(
                        hits=extra_processed.hits, candidates=candidates, selection=selection, policy=policy,
                        owner_user_id=owner, reranker_scores=extra_processed.reranker_scores,
                    )
                    extra_sources.append(tuple(kept if extra.keep is None else kept[:extra.keep]))
                    extra_reranker_scores.append(extra_processed.reranker_scores)
                decided_by = source_origins(sources, extra_sources)
                post_policy = getattr(self._post_processor, "_policy", None)
                sources = union_ranked_sources(
                    sources, extra_sources, cap=union_cap,
                    near_duplicate_threshold=getattr(post_policy, "near_duplicate_threshold", None),
                    max_per_resource=getattr(getattr(post_policy, "source_filters", None), "max_per_resource", None),
                    min_relevance=getattr(post_policy, "min_relevance", None),
                )
            guarded = sources_above_floor(sources, min_relevance=policy.min_reranker_relevance)
            if len(guarded) != len(sources):
                log_metric(
                    "stage_failure", stage="library_retrieval", outcome="failure", provider="qdrant",
                    error_class="RelevanceFloorViolation",
                )
                sources = guarded
            if policy.document_overview_sources:
                sources = _with_document_overview(
                    sources, hits=hits, candidates=candidates, selection=selection, policy=policy,
                    owner_user_id=owner, reranker_scores=processed.reranker_scores,
                )
            if callable(widen):
                hit_by_id = {hit.id: hit for hit in processed.hits}
                processed = widen(
                    processed,
                    seeds=[hit_by_id[source.point_id] for source in sources if source.point_id in hit_by_id],
                    candidates=candidates, owner_user_id=owner,
                )
            # Copied while the leases are held, like the sources themselves.
            # Neighbours widen a kept source's text; they never add a label.
            sources = _merge_neighbor_context(
                sources=sources,
                neighbors=processed.context_neighbors,
                owner_user_id=owner,
            )
            # Plan 2026-11-10 (phase 1): the retrieval funnel in one line -- how
            # many hits the search returned, how many the rerank cut and the
            # floor kept, how many near duplicates were skipped, how many the
            # page diversity and authorization left, and the sub-queries and
            # neighbours added.  Counts only, never text.
            log_metric(
                "retrieval_counts",
                stage="library_retrieval",
                candidates_in=len(hits),
                kept=len(processed.hits),
                near_duplicates_dropped=len(processed.near_duplicate_ids),
                after_diversity=primary_sources,
                sub_queries=len(extra_queries),
                neighbors_added=sum(len(chunks) for chunks in processed.context_neighbors.values()),
                selected=len(sources),
            )
            capture_candidates: tuple[RetrievalCaptureCandidate, ...] = ()
            capture_status: str | None = None
            if capture_retrieval:
                # Only an actual rerank invocation has an exact bounded input
                # set and raw logits. Never substitute final prompt sources.
                if not processed.rerank_window or not processed.reranker_scores:
                    capture_status = "not_captured_missing_rerank_window"
                else:
                    # Validate the exact provider input while its search leases
                    # are live.  This temporary value never escapes the decision.
                    capture_sources = _authorized_sources(
                        hits=processed.rerank_window, candidates=candidates,
                        selection=selection, policy=policy, owner_user_id=owner,
                        reranker_scores=processed.reranker_scores, capture_window=True,
                    )
                    if len(capture_sources) != len(processed.rerank_window):
                        raise LibraryRetrievalUnavailable("library capture candidate provenance is incomplete")
                    source_by_point = {source.point_id: source for source in capture_sources}
                    if len(source_by_point) != len(capture_sources):
                        raise LibraryRetrievalUnavailable("library capture candidate IDs are not unique")
                    provenance_by_point: dict[UUID, object] = {}
                    for candidate in candidates:
                        selected = tuple(
                            source for source in capture_sources
                            if source.resource_id == candidate.resource_id and source.version_id == candidate.version_id
                        )
                        if not selected:
                            continue
                        provenance = self._management.get_search_capture_chunk_provenance(
                            candidate=candidate,
                            holder=lease_holder,
                            chunk_indices=tuple(source.chunk_index for source in selected),
                        )
                        if provenance is None:
                            capture_status = "not_captured_missing_chunk_provenance"
                            break
                        if len(provenance) != len(selected):
                            raise LibraryRetrievalUnavailable("library capture manifest provenance is incomplete")
                        for source, item in zip(selected, provenance, strict=True):
                            if (
                                getattr(item, "chunk_index", None) != source.chunk_index
                                or getattr(item, "text_sha256", None) != source.text_digest
                            ):
                                raise LibraryRetrievalUnavailable("library capture manifest provenance does not match search")
                            provenance_by_point[source.point_id] = item
                    else:
                        if len(provenance_by_point) != len(capture_sources):
                            raise LibraryRetrievalUnavailable("library capture manifest provenance is incomplete")
                        projected: list[RetrievalCaptureCandidate] = []
                        for rank, hit in enumerate(processed.rerank_window, start=1):
                            source = source_by_point.get(hit.id)
                            item = provenance_by_point.get(hit.id)
                            raw_score = processed.reranker_scores.get(hit.id)
                            if source is None or item is None or raw_score is None:
                                raise LibraryRetrievalUnavailable("library capture candidate provenance is incomplete")
                            projected.append(RetrievalCaptureCandidate(
                                point_id=source.point_id, resource_id=source.resource_id,
                                version_id=source.version_id, chunk_index=source.chunk_index,
                                retrieval_rank=rank,
                                extraction_manifest_sha256=getattr(item, "extraction_manifest_sha256"),
                                chunk_policy_sha256=getattr(item, "chunk_policy_sha256"),
                                text_sha256=getattr(item, "text_sha256"), raw_reranker_score=float(raw_score),
                            ))
                        capture_candidates = tuple(projected)
                        capture_status = (
                            "captured_pending_export"
                            if isinstance(processed.reranker_revision, str) and isinstance(embedding_revision, str)
                            else "not_captured_missing_provider_revision"
                            if not isinstance(processed.reranker_revision, str)
                            else "not_captured_missing_embedding_revision"
                        )
        except (LibraryAccessDenied, LibraryConflict, LibraryRetrievalUnavailable) as error:
            log_metric(
                "stage_failure", stage="library_retrieval", outcome="failure", provider="qdrant",
                duration_ms=max(0, int((monotonic() - retrieval_started) * 1000)), error_class=type(error).__name__,
            )
            raise
        except Exception as error:
            log_metric(
                "stage_failure", stage="library_retrieval", outcome="failure", provider="qdrant",
                duration_ms=max(0, int((monotonic() - retrieval_started) * 1000)), error_class=type(error).__name__,
            )
            raise LibraryRetrievalUnavailable("library retrieval is unavailable") from error
        finally:
            # Prompt assembly copies source text before this boundary.  Leases
            # protect a vector version only while it is queried, not through a
            # later inference call that uses copied immutable source text.
            # B1: one statement releases every lease of this request's holder;
            # a management port without the bulk release keeps the loop.
            release_all = getattr(self._management, "release_search_candidates", None)
            to_release = leased_candidates or candidates
            if callable(release_all) and to_release:
                try:
                    release_all(holder=lease_holder)
                except Exception:
                    log_metric(
                        "stage_failure", stage="cleanup", outcome="failure",
                        provider="qdrant", error_class="LibraryLeaseReleaseFailed",
                    )
                to_release = []
            for candidate in to_release:
                try:
                    self._management.release_search_candidate(
                        lease_id=candidate.lease.id,
                        holder=lease_holder,
                    )
                except Exception:
                    # Expiry remains a cleanup backstop; never convert a safe
                    # retrieval result into a false model retry.  Still emit
                    # one safe operational event with no source identifiers.
                    log_metric(
                        "stage_failure", stage="cleanup", outcome="failure",
                        provider="qdrant", error_class="LibraryLeaseReleaseFailed",
                    )
        threshold_status = (
            f"evaluated:{policy.reranker_calibration_version}"
            if policy.min_reranker_relevance is not None
            else "not_configured"
        )
        trace_facts = retrieval_trace_facts(
            hits=hits, processed=processed, sources=sources, policy=policy,
            candidate_limit=getattr(self._post_processor, "rerank_candidate_limit", DEFAULT_RERANK_CANDIDATES),
            extra_reranker_scores=extra_reranker_scores, decided_by=decided_by,
        )
        decision = RetrievalDecision(
            selection, sources, threshold_status, not sources, processed.status,
            trace_facts=trace_facts,
            capture_candidates=capture_candidates,
            capture_query_sha256=sha256(query.strip().encode("utf-8")).hexdigest() if capture_candidates else None,
            capture_embedding_revision=embedding_revision if capture_candidates else None,
            capture_reranker_revision=processed.reranker_revision if capture_candidates else None,
            capture_status=capture_status,
            capture_rerank_query_sha256=(
                sha256(rerank_text.encode("utf-8")).hexdigest() if capture_candidates else None
            ),
        )
        log_metric(
            "stage_end", stage="library_retrieval", outcome="success", provider="qdrant",
            duration_ms=max(0, int((monotonic() - retrieval_started) * 1000)),
            input_candidates=len(candidates), selected=len(decision.sources),
        )
        return decision


def build_source_grounded_prompt(
    *,
    question: str,
    decision: RetrievalDecision,
    image_observations: Iterable[ImageObservation] = (),
    max_answer_tokens: int = MAX_ANSWER_TOKENS,
    serving_context_tokens: int = SERVING_CONTEXT_TOKENS,
    image_reserve_tokens: int = 0,
    token_counter: TokenCounter = _CONSERVATIVE_COUNTER,
    prior_messages: Sequence[tuple[str, str]] = (),
    template_overhead_tokens: int = TEMPLATE_OVERHEAD_TOKENS,
    additional_system_instruction: str | None = None,
    has_image: bool = False,
    prompt_system: PromptSystem = "v9",
    answer_language: str | None = None,
) -> SourceGroundedPrompt:
    """Build an injection-resistant source-backed prompt with every source whole.

    ``answer_language`` (plan 2026-11-08 A8, "English then Arabic") names
    the language the current-question line asks for; ``None`` is the
    question's own.  ``prompt.language`` stays the question's (the source line).

    The caller must bypass generation when ``decision.no_context`` is true.
    ``has_image`` selects the instructions for a question with one verified
    image attached (see ``_instructions``).

    Nothing is trimmed (owner, 2026-11-02): every selected source goes in
    whole under its full header, and the conversation history is bounded only
    by its message count.  ``_final_window_check`` then rejects the prompt only
    when the exact MedMo counter proves it cannot fit the serving window.

    ``prompt_system="v10"`` builds the English v10 prompt (and its plan call)
    for a text question; an image question keeps the v9 image contract.
    """
    if decision.no_context:
        raise LibraryConflict("no-context decision must bypass model generation")
    _validate_prompt_inputs(
        question=question,
        max_answer_tokens=max_answer_tokens,
        serving_context_tokens=serving_context_tokens,
        image_reserve_tokens=image_reserve_tokens,
        template_overhead_tokens=template_overhead_tokens,
        additional_system_instruction=additional_system_instruction,
    )
    if not isinstance(has_image, bool):
        raise LibraryConflict("source prompt image flag is invalid")
    sources = tuple(decision.sources)[:_MAX_PROMPT_SOURCES]
    if not sources:
        raise LibraryConflict("source-grounded prompt has no source context")
    _validate_prompt_system(prompt_system)
    language = question_language(question)
    observations = tuple(image_observations)
    v10 = prompt_system == "v10" and not has_image and not observations
    instructions = answer_prompts.V10_SYSTEM if v10 else _instructions(language, has_image=has_image)
    if additional_system_instruction is not None:
        instructions += "\n\n" + additional_system_instruction.strip()
    observation_blocks = [
        "<image_observation_json>\n"
        + _encode_untrusted(observation.text)
        + "\n</image_observation_json>"
        for observation in observations
    ]
    # Preserve the complete immutable retrieval provenance while relabelling
    # in prompt order.  In particular, hybrid RRF provenance is not
    # interchangeable with a dense cosine score and must survive this copy.
    prompt_sources = tuple(
        replace(source, label=f"S{index}") for index, source in enumerate(sources, start=1)
    )
    # v7: the label opens a plain line the model can copy; every title on it
    # is encoded untrusted data, and so is the excerpt.
    source_blocks = [
        "<source_data_json>\n"
        + render_source_prompt_header(source_prompt_header(source, label=source.label))
        + "\n"
        + _encode_untrusted(source.text)
        + "\n</source_data_json>"
        for source in prompt_sources
    ]
    history_block = _conversation_history_block(_conversation_turns(prior_messages))
    if v10:
        return _v10_source_grounded_prompt(
            question=question, language=language, instructions=instructions,
            context_parts=(history_block, "\n\n".join(source_blocks)), prompt_sources=prompt_sources,
            max_answer_tokens=max_answer_tokens, serving_context_tokens=serving_context_tokens,
            token_counter=token_counter, template_overhead_tokens=template_overhead_tokens,
        )
    # Keep the active task nearest the generation boundary. Source excerpts
    # and older turns must not become a replacement question on a topic switch.
    user = "\n\n".join(part for part in (
        history_block,
        "\n\n".join(source_blocks),
        "\n\n".join(observation_blocks),
        # Plan 2026-11-08 A5: the language rule closes a text question's turn;
        # an image question keeps the image contract's line unchanged.
        _current_question_block(
            question, _answer_language(answer_language, language), cite=True,
            language_rule=not has_image and not observations,
        ),
    ) if part).strip()
    messages = (("system", instructions), ("user", user))
    _final_window_check(
        messages, stage="source_grounded_prompt", token_counter=token_counter,
        serving_context_tokens=serving_context_tokens, max_answer_tokens=max_answer_tokens,
        template_overhead_tokens=template_overhead_tokens, image_reserve_tokens=image_reserve_tokens,
    )
    lms_groups_from_sources(prompt_sources)
    return SourceGroundedPrompt(
        messages=messages,
        sources=prompt_sources,
        max_answer_tokens=max_answer_tokens,
        language=language,
    )


def _v10_source_grounded_prompt(
    *,
    question: str,
    language: str,
    instructions: str,
    context_parts: Sequence[str],
    prompt_sources: tuple[LibrarySource, ...],
    max_answer_tokens: int,
    serving_context_tokens: int,
    token_counter: TokenCounter,
    template_overhead_tokens: int,
) -> SourceGroundedPrompt:
    """The v10 answer prompt and its plan call over the same data blocks.

    Answer: history, sources, (the plan, inserted later), the question, the
    reminder.  Plan: history, sources, the question, the plan reminder.
    """
    question_block = _v10_question_block(question)
    tail = question_block + "\n\n" + answer_prompts.V10_REMINDER
    context = "\n\n".join(part for part in context_parts if part)
    user = (context + "\n\n" + tail) if context else tail
    plan_user = "\n\n".join(part for part in (context, question_block, plan_prompts.REMINDER) if part)
    messages = (("system", instructions), ("user", user))
    plan_messages = (("system", plan_prompts.INSTRUCTION), ("user", plan_user))
    for stage, checked in (("source_grounded_prompt", messages), ("question_plan_prompt", plan_messages)):
        _final_window_check(
            checked, stage=stage, token_counter=token_counter,
            serving_context_tokens=serving_context_tokens, max_answer_tokens=max_answer_tokens,
            template_overhead_tokens=template_overhead_tokens, image_reserve_tokens=0,
        )
    lms_groups_from_sources(prompt_sources)
    return SourceGroundedPrompt(
        messages=messages,
        sources=prompt_sources,
        max_answer_tokens=max_answer_tokens,
        language=language,
        prompt_version=answer_prompts.V10_VERSION,
        plan_messages=plan_messages,
        question_tail=tail,
    )


def with_question_plan(prompt: SourceGroundedPrompt, plan: "plan_prompts.QuestionPlan") -> SourceGroundedPrompt:
    """Insert a validated plan as ``<plan_json>`` just before the v10 question.

    The plan is model output over untrusted data, so it goes in as encoded
    data (no ``<``/``>``/``&`` can close a block); the question stays last.
    """
    if prompt.question_tail is None or len(prompt.messages) != 2 or prompt.messages[1][0] != "user":
        raise LibraryConflict("only a v10 sourced prompt takes a question plan")
    user = prompt.messages[1][1]
    if not user.endswith(prompt.question_tail):
        raise LibraryConflict("v10 prompt question boundary is invalid")
    encoded = (
        plan_prompts.plan_json(plan)
        .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    )
    block = render(answer_prompts.V10_PLAN_BLOCK, plan_json=encoded)
    head = user[: len(user) - len(prompt.question_tail)]
    return replace(
        prompt,
        messages=(prompt.messages[0], ("user", head + block + "\n\n" + prompt.question_tail)),
    )


def _final_window_check(
    messages: Sequence[tuple[str, str]],
    *,
    stage: str,
    token_counter: TokenCounter,
    serving_context_tokens: int,
    max_answer_tokens: int,
    template_overhead_tokens: int,
    image_reserve_tokens: int,
) -> None:
    """The one safety check of an untrimmed prompt (see ``check_prompt_fits_serving_window``).

    An exact MedMo count that overflows raises ``PromptBudgetExceeded`` (a
    ``LibraryConflict``: the job fails before any model call).  A byte-bound
    estimate that overflows is only recorded; the model server decides.
    """

    check = check_prompt_fits_serving_window(
        messages,
        counter=token_counter,
        serving_context_tokens=serving_context_tokens,
        max_answer_tokens=max_answer_tokens,
        template_overhead_tokens=template_overhead_tokens,
        image_reserve_tokens=image_reserve_tokens,
    )
    if not check.fits:
        log_metric(
            "prompt_window_estimate_exceeded", stage=stage,
            counter="conservative_utf8", prompt_tokens=check.tokens,
        )


def source_prompt_header(source: LibrarySource, *, label: str) -> dict[str, object]:
    """What the model sees about one source (prompt v6, M13 T19; rendered as a v7 line).

    Only what a student would recognise: the ``label`` to cite, the ``book``
    (resource title, else the stored file name), the ``lesson`` and the LMS
    ``component``, and human page numbers -- ``slides`` for a PPTX, whose
    loader stores one page per slide, and nothing for lesson notes, which have
    no page.  Payload pages are zero-based; the header adds one.  Absent values
    are omitted rather than sent as ``null``; a title longer than
    ``_MAX_HEADER_TITLE_CHARS`` is cut with an ellipsis.  The opaque provenance (refs,
    ids, chunk index, spans, digests) stays on the source for the audit rows
    and traces; the model never needs it.  The header is always complete:
    no budget drops the lesson or the book (owner, 2026-11-02).
    """

    header: dict[str, object] = {"label": label}
    book = source.resource_title or source.source_name
    if book:
        header["book"] = _header_title(book)
    if source.lesson_title:
        header["lesson"] = _header_title(source.lesson_title)
    if source.component:
        header["component"] = source.component
    unit = source_page_unit(source_name=source.source_name, component=source.component)
    if source.pages and unit is not None:
        header[unit] = [page + _DISPLAY_PAGE_BASE for page in source.pages]
    return header


def render_source_prompt_header(header: Mapping[str, object]) -> str:
    """The v7 label line of one source block (M13 F2).

    ``[S1] book "Guyton" — lesson "The Retina" — component document — pages 44, 45``:
    the server's label first and unencoded, so the model sees the exact
    marker it must copy right before the excerpt; each title encoded with
    ``_encode_untrusted``, so a title can neither close the block nor carry a
    ``[S#]`` of its own; component and page numbers as plain words.  Absent
    fields are omitted, exactly as in ``source_prompt_header``.
    """

    label = header.get("label")
    if not isinstance(label, str) or re.fullmatch(r"S[1-9][0-9]*", label) is None:
        raise LibraryConflict("source header label is invalid")
    parts: list[str] = []
    for key in ("book", "lesson"):
        value = header.get(key)
        if value is not None:
            if not isinstance(value, str):
                raise LibraryConflict("source header title is invalid")
            parts.append(f"{key} {_encode_untrusted(value)}")
    component = header.get("component")
    if component is not None:
        if component not in LMS_RESOURCE_COMPONENTS:
            raise LibraryConflict("source header component is invalid")
        parts.append(f"component {component}")
    for unit in ("pages", "slides"):
        numbers = header.get(unit)
        if numbers is not None:
            if not isinstance(numbers, list) or not all(type(number) is int and number >= 1 for number in numbers):
                raise LibraryConflict("source header pages are invalid")
            parts.append(f"{unit} " + ", ".join(str(number) for number in numbers))
    return f"[{label}]" + ("" if not parts else " " + _SOURCE_HEADER_SEPARATOR.join(parts))


def source_page_unit(*, source_name: str | None, component: str | None) -> Literal["pages", "slides"] | None:
    """How a source's page numbers are named to the model and the student.

    The one rule for the prompt header (T19) and the server-rendered source
    line (T20): ``None`` for a pageless component (lesson ``notes``),
    ``"slides"`` when the stored file is a PPTX (its loader keeps one page per
    slide), else ``"pages"``.  The file format decides, not ``component``: a
    ``slides`` lecture stored as PDF, or a point with no file name, is
    numbered in pages.
    """

    if component in _PAGELESS_COMPONENTS:
        return None
    if (source_name or "").lower().endswith(_SLIDE_FILE_SUFFIXES):
        return "slides"
    return "pages"


# M13 T20: how the server-built source line names each kind of source.
_SOURCE_LINE_ICONS: dict[str | None, str] = {"pages": "📕", "slides": "📑", None: "📝"}
_SOURCE_LINE_UNIT_NAMES: dict[str, tuple[str, str]] = {"pages": ("ص", "ص"), "slides": ("شريحة", "شرائح")}
_SOURCE_LINE_DASH = " — "


def _display_page_ranges(pages: Iterable[int]) -> tuple[str, bool]:
    """Human (1-based) page numbers as ``44–45، 50``, and whether there are several."""

    numbers = sorted({page + _DISPLAY_PAGE_BASE for page in pages})
    ranges: list[str] = []
    start = previous = numbers[0]
    for number in (*numbers[1:], None):
        if number is not None and number == previous + 1:
            previous = number
            continue
        ranges.append(str(start) if start == previous else f"{start}–{previous}")
        if number is not None:
            start = previous = number
    return "، ".join(ranges), len(numbers) > 1


def cited_source_line(source: LibrarySource) -> str:
    """One line of the «📚 المصادر» block for one cited source (M13 T20).

    ``[S1] 📕 <book> — <lesson> — ص 44–45`` for a book or a PDF lecture,
    ``[S2] 📑 <lecture> — شريحة 7`` for a PPTX, ``[S3] 📝 <lecture>`` for
    lesson notes, which have no page.  Every value comes from the stored
    source metadata, numbered by the same rule as the prompt header
    (``source_page_unit``, 1-based), so the student reads the page the
    server knows, never one the model wrote.
    """

    unit = source_page_unit(source_name=source.source_name, component=source.component)
    book = source.resource_title or source.source_name or "مصدر"
    parts = [_header_title(book)]
    if source.course_title and source.course_title != book:
        parts.insert(0, _header_title(source.course_title))
    if source.chapter_title and source.chapter_title not in (book, source.course_title):
        parts.append(_header_title(source.chapter_title))
    if source.lesson_title and source.lesson_title != book:
        parts.append(_header_title(source.lesson_title))
    pages = source.pages if source.pages else ((source.page,) if source.page is not None else ())
    if unit is not None and pages:
        numbers, several = _display_page_ranges(pages)
        one, many = _SOURCE_LINE_UNIT_NAMES[unit]
        parts.append(f"{many if several else one} {numbers}")
    return f"[{source.label}] {_SOURCE_LINE_DASH.join(parts)}"


def _human_cited_source_line(source: LibrarySource) -> str:
    return cited_source_line(source).removeprefix(f"[{source.label}] ")


# The owner's display format (2026-11-01): the answer carries a numbered
# marker, and the sources block maps each number to the book and its page.
CITATION_MARKER_TEMPLATE = "{{{{{number}}}}}"


def citation_marker(number: int) -> str:
    """``{{1}}``: the marker a delivered answer carries for its first cited source."""

    return CITATION_MARKER_TEMPLATE.format(number=number)


def numbered_source_line(source: LibrarySource, *, pages: Sequence[int] | None = None) -> str:
    """``<book> — ص 252``: the book and its page only, read from the stored metadata.

    ``pages`` (plan 2026-11-19, 4.6) names the cited page(s) instead of every
    page the source covers; it must be among the source's own pages.
    """

    unit = source_page_unit(source_name=source.source_name, component=source.component)
    parts = [_header_title(source.resource_title or source.source_name or "مصدر")]
    own = source.pages if source.pages else ((source.page,) if source.page is not None else ())
    if pages is not None and pages and all(page in own for page in pages):
        own = tuple(pages)
    pages = own
    if unit is not None and pages:
        numbers, several = _display_page_ranges(pages)
        one, many = _SOURCE_LINE_UNIT_NAMES[unit]
        parts.append(f"{many if several else one} {numbers}")
    return _SOURCE_LINE_DASH.join(parts)


# Plan 2026-11-19 (4.6): the page a cited sentence came from.  Words are
# compared case-folded without combining marks; a number weighs more than a
# word, and a word every page of the source shares weighs nothing (data, not
# a word list).
_PAGE_WORD = re.compile(r"\w+", re.UNICODE)
_PAGE_MARKS = re.compile(r"[\u064B-\u065F\u0670\u0610-\u061A\u06D6-\u06ED]")
_PAGE_NUMBER_WEIGHT = 3.0
_SENTENCE_END = re.compile(r"[.!?؟\n]")
#: The largest shift tried when aligning a chunk's spans to its stripped text.
_MAX_SPAN_SHIFT = 4
#: The best page must beat the next by this much, else the seed page stands.
DEFAULT_CITATION_PAGE_MIN_MARGIN = 1.0
#: And it must share at least this much with the sentence.
DEFAULT_CITATION_PAGE_MIN_OVERLAP = 2.0


def _page_words(text: str) -> set[str]:
    words = (_PAGE_MARKS.sub("", word.casefold()) for word in _PAGE_WORD.findall(text))
    return {word for word in words if word.isdigit() or len(word) >= 3}


def _span_alignment(text: str, spans: Sequence[SourceSpan]) -> int:
    """How far the chunk's first span sits from the start of its stored text.

    The stored text is stripped, so it can start a character or two off the
    first span; pages are joined by a line break, so the shift that puts a
    line break right before most later spans is the right one.  ``0`` for a
    single span.
    """

    if len(spans) < 2:
        return 0
    base = spans[0].start

    def fits(shift: int) -> int:
        return sum(
            1 for span in spans[1:]
            if 0 < span.start - base + shift <= len(text) and text[span.start - base + shift - 1] == "\n"
        )

    return max(range(-_MAX_SPAN_SHIFT, _MAX_SPAN_SHIFT + 1), key=lambda shift: (fits(shift), -abs(shift)))


def source_page_texts(source: LibrarySource) -> tuple[tuple[int, str], ...]:
    """Each page's own text inside ``source.text`` (0-based pages), from its spans.

    A source is a contiguous, stripped slice of the version's extracted text;
    its first span starts at its first character.  A merged source keeps the
    offsets of each chunk inside ``source.text`` (``merged_parts``).
    """

    parts = source.merged_parts or (MergedChunkPart(
        chunk_index=source.chunk_index, start=0, end=len(source.text), page=source.page,
        pages=tuple(source.pages), source_spans=tuple(source.source_spans),
    ),)
    found: list[tuple[int, str]] = []
    for part in parts:
        text = source.text[part.start:part.end]
        spans = [span for span in part.source_spans if span.page is not None]
        if not spans:
            continue
        base = spans[0].start - _span_alignment(text, spans)
        for span in spans:
            segment = text[max(0, span.start - base):max(0, span.end - base)]
            if segment.strip():
                found.append((int(span.page), segment))
    return tuple(found)


def cited_page_for(
    sentence: str, source: LibrarySource, *,
    min_margin: float = DEFAULT_CITATION_PAGE_MIN_MARGIN, min_overlap: float = DEFAULT_CITATION_PAGE_MIN_OVERLAP,
) -> int | None:
    """The 0-based page of ``source`` the cited ``sentence`` matches best, or ``None``.

    ``None`` when the source has one page or none, when no page shares enough
    with the sentence, or when two pages tie within ``min_margin``.
    """

    pages: dict[int, set[str]] = {}
    for page, text in source_page_texts(source):
        pages.setdefault(page, set()).update(_page_words(text))
    if len(pages) < 2:
        return None
    shared = set.intersection(*pages.values())
    wanted = _page_words(sentence) - shared
    if not wanted:
        return None
    scored = sorted(
        ((sum(_PAGE_NUMBER_WEIGHT if word.isdigit() else 1.0 for word in wanted & words), page)
         for page, words in pages.items()),
        key=lambda item: (-item[0], item[1]),
    )
    best, page = scored[0]
    runner_up = scored[1][0] if len(scored) > 1 else 0.0
    if best < min_overlap or best - runner_up < min_margin:
        return None
    return page


def _sentence_before(body: str, position: int) -> str:
    """The sentence a citation marker at ``position`` closes."""

    text = _GROUPED_CITATION.sub(" ", body[:position]).rstrip()
    if text and _SENTENCE_END.match(text[-1]):
        text = text[:-1]
    ends = [match.end() for match in _SENTENCE_END.finditer(text)]
    return text[ends[-1]:] if ends else text


def apply_cited_sources_block(
    answer: str, *, sources: Sequence[LibrarySource], cited_labels: Iterable[str],
    exact_pages: bool = False,
) -> str:
    """Append the «📚 المصادر» block for exactly the displayed cited labels.

    ``cited_labels`` is M5.8's ``displayed_cited_labels``: only a source the
    delivered text actually cites gets a line, in prompt order (``S1``,
    ``S2``, ...).  No cited label, no block: an answer outside the sources
    never has one.  A block already closing ``answer`` is removed first, so
    the result carries exactly one, built here.

    ``exact_pages`` (plan 2026-11-19, 4.6): each marker names the page its
    sentence came from (:func:`cited_page_for`), so one book cited on two
    slides gets two numbers; a sentence no page clearly matches keeps the
    source's whole range, as before.
    """

    if not isinstance(answer, str):
        raise LibraryConflict("cited-sources answer is invalid")
    cited = frozenset(cited_labels)
    sent = {source.label for source in sources}
    if not cited <= sent:
        raise LibraryConflict("cited-sources label was never sent")
    body = strip_cited_sources_block(answer)
    by_label = {source.label: source for source in sources if source.label in cited}
    # Numbers follow the order a source is first cited in the answer; two
    # labels that name the same book and page share one number.
    numbers: dict[str, int] = {}

    def page_of(label: str, sentence: str | None) -> int | None:
        if not exact_pages or sentence is None:
            return None
        # No clear match keeps the whole range: a merged source's seed page
        # may not be where the sentence came from (review 2026-11-19).
        return cited_page_for(sentence, by_label[label])

    numbered_labels: set[str] = set()

    def number_for(label: str, sentence: str | None = None) -> int:
        numbered_labels.add(label)
        page = page_of(label, sentence)
        line = numbered_source_line(by_label[label], pages=(page,) if page is not None else None)
        return numbers.setdefault(line, len(numbers) + 1)

    def plain_marker(match):
        digits = _GROUPED_CITATION_ITEM.findall(match.group(1))
        labels = tuple("S" + digit for digit in digits)
        # Unknown groups never manufacture partial references. Bare S1/S2
        # and free-text medical ranges are outside this display grammar.
        if any(digit.startswith("0") for digit in digits) or any(label not in by_label for label in labels):
            return ""
        sentence = _sentence_before(match.string, match.start()) if exact_pages else None
        return "".join(
            citation_marker(number)
            for number in dict.fromkeys(number_for(label, sentence) for label in labels)
        )

    body = _GROUPED_CITATION.sub(plain_marker, body)
    # Every cited source keeps its line, as before: one without a marker in
    # the text (an answer rendered again) is numbered after the rest, in
    # prompt order.
    for source in sources:
        if source.label in cited and source.label not in numbered_labels:
            number_for(source.label)
    lines = tuple(f"• {citation_marker(number)}{line}" for line, number in numbers.items())
    return append_cited_sources_block(body, lines)


def _header_title(value: str) -> str:
    value = " ".join(value.split())
    if len(value) <= _MAX_HEADER_TITLE_CHARS:
        return value
    return value[: _MAX_HEADER_TITLE_CHARS - 1].rstrip() + "…"


def build_outside_sources_prompt(
    *,
    question: str,
    prior_messages: Sequence[tuple[str, str]] = (),
    max_answer_tokens: int = MAX_ANSWER_TOKENS,
    serving_context_tokens: int = SERVING_CONTEXT_TOKENS,
    token_counter: TokenCounter = _CONSERVATIVE_COUNTER,
    template_overhead_tokens: int = TEMPLATE_OVERHEAD_TOKENS,
    additional_system_instruction: str | None = None,
    prompt_system: PromptSystem = "v9",
    answer_language: str | None = None,
    service_lead: bool = False,
) -> SourceGroundedPrompt:
    """Build the general-knowledge prompt (v5 on, M5.3) for a library question no excerpt matched.

    ``answer_language``: as for ``build_source_grounded_prompt`` (plan 2026-11-08 A8).

    It carries no ``source_data_json`` block and no label, so ``sources`` is
    empty and nothing the model writes can count as a citation.  The user
    message is rendered exactly like the sourced prompt's (history as escaped
    JSON data, the current question last).  Like the sourced prompt it is
    never trimmed: the history is bounded by its message count only, and the
    same final window check applies.
    """
    _validate_prompt_inputs(
        question=question,
        max_answer_tokens=max_answer_tokens,
        serving_context_tokens=serving_context_tokens,
        image_reserve_tokens=0,
        template_overhead_tokens=template_overhead_tokens,
        additional_system_instruction=additional_system_instruction,
    )
    _validate_prompt_system(prompt_system)
    language = question_language(question)
    v10 = prompt_system == "v10"
    instructions = outside_prompts.V10_SYSTEM if v10 else _outside_sources_instructions(language, service_lead=service_lead)
    if additional_system_instruction is not None:
        instructions += "\n\n" + additional_system_instruction.strip()
    question_part = (
        _v10_question_block(question) + "\n\n" + outside_prompts.V10_REMINDER
        if v10 else _current_question_block(question, _answer_language(answer_language, language))
    )
    user = "\n\n".join(part for part in (
        _conversation_history_block(_conversation_turns(prior_messages)),
        question_part,
    ) if part).strip()
    messages = (("system", instructions), ("user", user))
    _final_window_check(
        messages, stage="outside_sources_prompt", token_counter=token_counter,
        serving_context_tokens=serving_context_tokens, max_answer_tokens=max_answer_tokens,
        template_overhead_tokens=template_overhead_tokens, image_reserve_tokens=0,
    )
    return SourceGroundedPrompt(
        messages=messages,
        sources=(),
        max_answer_tokens=max_answer_tokens,
        language=language,
        prompt_version=answer_prompts.V10_VERSION if v10 else SOURCE_GROUNDED_PROMPT_VERSION,
    )


def _validate_prompt_inputs(
    *,
    question: str,
    max_answer_tokens: int,
    serving_context_tokens: int,
    image_reserve_tokens: int,
    template_overhead_tokens: int,
    additional_system_instruction: str | None,
) -> None:
    if not isinstance(question, str) or not question.strip() or len(question) > _MAX_QUERY_CHARS:
        raise LibraryConflict("library prompt question is invalid")
    if (
        not isinstance(serving_context_tokens, int)
        or isinstance(serving_context_tokens, bool)
        or not 0 < serving_context_tokens <= MAX_SERVING_CONTEXT_TOKENS
    ):
        raise LibraryConflict("library total token budget is invalid")
    if (
        not isinstance(image_reserve_tokens, int)
        or isinstance(image_reserve_tokens, bool)
        or image_reserve_tokens < 0
    ):
        raise LibraryConflict("library image token reserve is invalid")
    if (
        not isinstance(max_answer_tokens, int)
        or isinstance(max_answer_tokens, bool)
        or not _MIN_ANSWER_TOKENS <= max_answer_tokens < serving_context_tokens - image_reserve_tokens
    ):
        raise LibraryConflict("library answer token budget is invalid")
    if not isinstance(template_overhead_tokens, int) or not 0 <= template_overhead_tokens <= MAX_TEMPLATE_OVERHEAD_TOKENS:
        raise LibraryConflict("prompt template overhead is invalid")
    if additional_system_instruction is not None and (
        not isinstance(additional_system_instruction, str)
        or not additional_system_instruction.strip()
        or len(additional_system_instruction.encode("utf-8")) > 4_000
    ):
        raise LibraryConflict("additional system instruction is invalid")


def _conversation_turns(prior_messages: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    # Earlier turns are conversational context only.  Caller-supplied system
    # messages must never override the grounded source policy, so retain only
    # user/assistant turns; ``_normalize_prior_messages`` bounds their count.
    return tuple(
        item for item in _normalize_prior_messages(prior_messages)
        if item[0] in {"user", "assistant"}
    )


def _conversation_history_block(retained_history: Sequence[tuple[str, str]]) -> str:
    # Keep verified conversation available as data, not assistant-role
    # examples that MedMo can continue instead of answering this turn.
    if not retained_history:
        return ""
    history_json = "[" + ",".join(
        '{"role":' + json.dumps(role) + ',"content":' + _encode_untrusted(content) + "}"
        for role, content in retained_history
    ) + "]"
    return "<conversation_history_json>\n" + history_json + "\n</conversation_history_json>"


def _current_question_block(question: str, language: str, *, cite: bool = False, language_rule: bool = True) -> str:
    answer_language = "Arabic" if language == "ar" else "English"
    reminder = f"; {_CITE_REMINDER}" if cite else ""
    return render(
        answer_prompts.CURRENT_QUESTION,
        answer_language=answer_language, cite_suffix=reminder, question=_encode_untrusted(question.strip()),
        # Plan 2026-11-08 A5 (v11): the model follows the user turn, so the
        # rule (language, English medical terms) is its last line.
        # Harness² L2 (2026-11-09): a labelled line just before the question.
        language_rule=(LANGUAGE_RULE_HEADER + render_language_rule("ar" if language == "ar" else "en") + "\n")
        if language_rule else "",
    )


def _answer_language(answer_language: str | None, language: str) -> str:
    """The language the question line asks for: an explicit ``ar``/``en``, else the question's."""

    if answer_language is None:
        return language
    if answer_language not in ("ar", "en"):
        raise LibraryConflict("library answer language is invalid")
    return answer_language


def _v10_question_block(question: str) -> str:
    """The v10 question line: no language is named, the model reads the question."""
    return render(answer_prompts.V10_QUESTION, question=_encode_untrusted(question.strip()))


def _validate_prompt_system(prompt_system: object) -> None:
    if prompt_system not in ("v9", "v10"):
        raise LibraryConflict("prompt system is invalid")


def _native_followup_anchor(question: str, history: Sequence[tuple[str, str]], follow_up: bool) -> str | None:
    """The nearest earlier student message, for a turn the turn analysis called a follow-up.

    2026-11-05 (plan A): whether a message continues the previous exchange is
    decided by the turn analysis (``turn_type=follow_up``), never by a list of
    phrases.  Assistant answers (which may themselves be wrong) never anchor.
    """

    if not follow_up:
        return None
    current = " ".join(question.split())
    for role, content in reversed(history):
        if role != "user" or not content.strip() or " ".join(content.split()) == current:
            continue
        return content.strip()[:256]
    return None


def build_native_retrieval_query(
    *, question: str, prior_messages: Sequence[tuple[str, str]], follow_up: bool = False,
) -> str:
    """Search the current topic; a follow-up also names the student's previous message."""
    if not isinstance(question, str) or not question.strip():
        raise LibraryConflict("native retrieval question is invalid")
    history = _normalize_prior_messages(prior_messages)
    question_text = question.strip()
    if len(question_text) > _MAX_QUERY_CHARS:
        raise LibraryConflict("native retrieval question is too long")
    current = f"user: {question_text}"
    if len(current) > _MAX_QUERY_CHARS:
        current = question_text
    anchor = _native_followup_anchor(question_text, history, follow_up)
    if anchor is None:
        return current
    available = _MAX_QUERY_CHARS - len(current) - len("prior_user_topic: ") - 1
    if available <= 0:
        return current
    return f"prior_user_topic: {anchor[:available]}\n{current}"


def _turn_search_plan(
    *,
    question: str,
    prior_messages: Sequence[tuple[str, str]],
    query: str,
    rerank_query: str,
    search_query: str | None,
    search_query_source: str,
    sub_queries: Sequence[str],
    sub_question_keep: int,
    decomposed_keep_max: int,
) -> tuple[str, str, str, tuple[ExtraRetrievalQuery, ...], int | None]:
    """The search of one turn (plan 2026-11-08 A7): main query, rerank text, status, extra searches, cap.

    With the defaults (``question``, no sub-questions) the deterministic
    query and its status are returned unchanged.
    """

    if search_query_source not in ("question", "rewrite", "both"):
        raise LibraryConflict("library search query source is invalid")
    status = "deterministic_baseline"
    extras: list[ExtraRetrievalQuery] = []
    if search_query_source != "question":
        rewrite = latin_search_text(search_query, max_chars=_MAX_QUERY_CHARS)
        if rewrite is None:
            status = "rewrite_fallback"
        elif search_query_source == "rewrite":
            query = rewrite
            rerank_query = build_native_rerank_query(
                question=question, prior_messages=prior_messages, rewritten_query=rewrite,
            )
            status = "rewrite_used"
        else:
            extras.append(ExtraRetrievalQuery(search_text=rewrite, rerank_text=rewrite))
            status = "rewrite_used"
    sub_texts = []
    for text in sub_queries:
        value = " ".join(text.split()) if isinstance(text, str) else ""
        if value and len(value) <= _MAX_QUERY_CHARS - len("user: ") and "\x00" not in value and value not in sub_texts:
            sub_texts.append(value)
    extras.extend(
        ExtraRetrievalQuery(search_text=f"user: {text}", rerank_text=text, keep=sub_question_keep) for text in sub_texts
    )
    return query, rerank_query, status, tuple(extras), decomposed_keep_max if sub_texts else None


def build_native_rerank_query(
    *,
    question: str,
    prior_messages: Sequence[tuple[str, str]],
    rewritten_query: str | None = None,
    follow_up: bool = False,
) -> str:
    """The cross-encoder reads the student's own words, never a role label.

    * A used rewrite is the rerank query as it is the search query.
    * An explicit follow-up reranks on ``<anchor>\\n<question>``: the same
      user-turn anchor the search resolves, without its ``prior_user_topic:``
      label, because a bare "why?" names no topic to score passages against.
    * Every other question reranks on the bare question.

    Built independently of ``build_native_retrieval_query`` (never by removing
    its prefixes), so the two constructions cannot silently converge.  The
    question appears exactly once, and an assistant answer never enters.
    """

    if rewritten_query is not None:
        if (
            not isinstance(rewritten_query, str)
            or not rewritten_query.strip()
            or len(rewritten_query) > _MAX_QUERY_CHARS
            or "\x00" in rewritten_query
        ):
            raise LibraryConflict("native rerank query is invalid")
        return rewritten_query.strip()
    if not isinstance(question, str) or not question.strip():
        raise LibraryConflict("native retrieval question is invalid")
    history = _normalize_prior_messages(prior_messages)
    question_text = question.strip()
    if len(question_text) > _MAX_QUERY_CHARS:
        raise LibraryConflict("native retrieval question is too long")
    anchor = _native_followup_anchor(question_text, history, follow_up)
    if anchor is None:
        return question_text
    available = _MAX_QUERY_CHARS - len(question_text) - 1
    if available <= 0:
        return question_text
    return f"{anchor[:available]}\n{question_text}"




# M5.3 (decision ق-ت): ``OUTSIDE_SOURCES_DECLARATIONS`` and its separator are
# declared in ``scr/DB/schemas/native_library.py`` (beside the decision they
# accompany, so the repository can check them) and re-exported from here.
OUTSIDE_SOURCES_RULE = "zero-displayed-citations-v1"


def outside_sources_declaration(*, language: str) -> str:
    """Return the fixed declaration for ``ar`` or ``en``; anything else refuses."""

    if not isinstance(language, str) or language not in OUTSIDE_SOURCES_DECLARATIONS:
        raise LibraryConflict("outside-sources declaration language is invalid")
    return OUTSIDE_SOURCES_DECLARATIONS[language]


def apply_outside_sources_declaration(answer: str, *, language: str, kind: str = "no_match") -> str:
    """Append a concise no-sources footer exactly once, removing legacy notices.

    Any declaration already opening ``answer``, in either language, is removed
    first (``strip_outside_sources_declarations``), so the result always holds
    exactly one declaration, in ``language``.  An answer that is nothing but a
    declaration refuses: there is no answer to declare.
    """

    outside_sources_declaration(language=language)  # Validate the supported language.
    if not isinstance(answer, str):
        raise LibraryConflict("outside-sources answer is invalid")
    # 2026-11-05: a copy of the footer the model wrote itself (seen inline,
    # after an RLM) is removed first, so the answer ends with exactly one.
    body = strip_outside_sources_declarations(strip_trailing_sources_lines(remove_presentation_marks(answer)))
    if not body.strip():
        raise LibraryConflict("outside-sources answer is empty")
    if kind not in GENERAL_KNOWLEDGE_FOOTERS:
        raise LibraryConflict("outside-sources footer kind is invalid")
    return body.rstrip() + OUTSIDE_SOURCES_SEPARATOR + GENERAL_KNOWLEDGE_FOOTERS[kind][language]


def no_context_response(*, language: str) -> str:
    if language == "ar":
        return "لا أجد هذا الموضوع في المصادر المختارة. حدّد المادة أو الفصل أو أضف مصدرًا مناسبًا."
    return "I could not find this in the selected sources. Please choose a course, chapter, or relevant source."


def normalize_citation_markers(answer: str, *, sent_labels: Iterable[str]) -> str:
    """Rewrite a grouped label list whose labels were all sent to ``[S1][S2]``.

    ``validate_answer_citations`` and ``strip_unknown_citations`` recognise only
    ``[S<n>]``.  Without this step a reply reading ``[S1, S2]`` would cite
    nothing, and a student would see markers with no source under them.
    Applied to the text that is delivered, so the delivered markers and the
    recorded cited labels stay equal.

    The rewrite is conservative because ``S<n>`` is also medical notation
    (sacral roots, heart sounds), and a rewritten bracket both changes the
    delivered text and becomes a displayed citation:

    * a range such as ``[S2-S4]`` is never expanded and never counts;
    * a list is rewritten only when every label in it was sent in the prompt;
      one unsent label leaves the whole bracket exactly as written, and none of
      it counts;
    * a number with a leading zero (``S01``) is never a sent label, so it too
      leaves the whole bracket as written.
    """

    if not isinstance(answer, str):
        raise LibraryConflict("answer citation text is invalid")
    if isinstance(sent_labels, str):
        raise LibraryConflict("sent source labels are invalid")
    sent = frozenset(sent_labels)
    if not all(isinstance(label, str) for label in sent):
        raise LibraryConflict("sent source labels are invalid")

    def _rewrite(match: re.Match[str]) -> str:
        digits = _GROUPED_CITATION_ITEM.findall(match.group(1))
        labels = [f"S{number}" for number in digits]
        if any(number.startswith("0") for number in digits) or not all(label in sent for label in labels):
            return match.group(0)
        return "".join(f"[{label}]" for label in labels)

    return _GROUPED_CITATION.sub(_rewrite, answer)


def validate_answer_citations(answer: str, sources: Sequence[LibrarySource]) -> CitationValidation:
    if not isinstance(answer, str):
        raise LibraryConflict("answer citation text is invalid")
    allowed = {source.label for source in sources}
    seen: list[str] = []
    unknown: list[str] = []
    for raw in _CITATION.findall(answer):
        label = f"S{raw}"
        target = seen if label in allowed else unknown
        if label not in target:
            target.append(label)
    return CitationValidation(tuple(seen), tuple(unknown), bool(seen))


def strip_unknown_citations(answer: str, validation: CitationValidation) -> str:
    """Remove only labels that could not have been present in the prompt."""
    if not validation.unknown_labels:
        return answer
    unknown = set(validation.unknown_labels)
    return _CITATION.sub(lambda match: "" if f"S{match.group(1)}" in unknown else match.group(0), answer)


def _normalize_prior_messages(values: Sequence[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    if len(values) > _MAX_PROMPT_HISTORY_MESSAGES:
        raise LibraryConflict("prompt history exceeds the bounded context")
    normalized: list[tuple[str, str]] = []
    for role, content in values:
        if role not in {"user", "assistant", "system"} or not isinstance(content, str):
            raise LibraryConflict("prompt history contains an invalid message")
        normalized.append((role, content))
    return tuple(normalized)


# Envelope costing is owned by ``scr.prompt_budget``; this alias keeps the
# established private name that other modules already import.
_prompt_tokens = prompt_envelope_tokens


def _require_hybrid_profile(candidates: Sequence[LibrarySearchCandidate]) -> None:
    """Refuse a leased version the library no longer serves, before any I/O.

    ``hybrid-v1`` is the only index profile (release track D1).  A historical
    ``dense-v1`` row is readable but never searchable, and a browser cannot
    select collections, so anything else fails before embedding or Qdrant.
    """

    if any(candidate.index_profile != HYBRID_INDEX_PROFILE for candidate in candidates):
        raise LibraryConflict("library index profile is invalid")


def _finite_score(value: object, *, field: str, required: bool) -> float | None:
    if value is None and not required:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not isfinite(float(value)):
        raise LibraryRetrievalUnavailable(f"{field} is invalid")
    return float(value)


def reranker_relevance_from_raw_score(raw_score: object) -> float:
    """Map one finite reranker logit to a stable 0..1 relevance display score.

    BGE reranker scores are ranking logits.  Sigmoid makes their scale easier
    to inspect, but does not calibrate them into a probability and must not be
    used as a retrieval threshold without a separately approved calibration.
    """

    if (
        not isinstance(raw_score, (int, float))
        or isinstance(raw_score, bool)
        or not isfinite(float(raw_score))
    ):
        raise LibraryRetrievalUnavailable("reranker score is invalid")
    score = float(raw_score)
    # Split at zero so large-magnitude logits never overflow exp().
    if score >= 0:
        return 1.0 / (1.0 + exp(-score))
    numerator = exp(score)
    return numerator / (1.0 + numerator)


def _with_document_overview(
    sources: tuple["LibrarySource", ...],
    *,
    hits: Sequence[LibraryRetrievalHit],
    candidates: Sequence[LibrarySearchCandidate],
    selection: LibrarySelection,
    policy: RetrievalPolicy,
    owner_user_id: str,
    reranker_scores: Mapping[UUID, float],
) -> tuple["LibrarySource", ...]:
    """``sources`` plus the one chosen file's own hits, spread over it, up to the overview size.

    Only when every authorized candidate is one resource (one chosen file); the
    added hits are this search's own, so nothing outside the selection or the
    leases is read, and ``_authorized_sources`` re-checks every provenance field.
    The result is in reading order (chunk index), the order an overview needs.
    """

    if len({candidate.resource_id for candidate in candidates}) != 1:
        return sources
    target = policy.document_overview_sources
    have = {source.point_id for source in sources}
    pool: dict[int, LibraryRetrievalHit] = {}
    for hit in hits:
        index = hit.payload.get("chunk_index")
        if hit.id not in have and isinstance(index, int) and not isinstance(index, bool):
            pool.setdefault(index, hit)
    need = target - len(sources)
    if need <= 0 or not pool:
        return sources
    ordered = [pool[index] for index in sorted(pool)]
    if len(ordered) > need:
        step = (len(ordered) - 1) / max(1, need - 1)
        ordered = [ordered[round(i * step)] for i in range(need)] if need > 1 else [ordered[0]]
    added = _authorized_sources(
        hits=ordered, candidates=candidates, selection=selection,
        policy=replace(policy, min_reranker_relevance=None, reranker_calibration_version=None), owner_user_id=owner_user_id,
        reranker_scores=reranker_scores,
    )
    log_metric("retrieval_counts", stage="library_retrieval", candidates_in=len(pool), kept=len(added))
    return tuple(sorted((*sources, *added), key=lambda source: (source.chunk_index, source.point_id)))


def _authorized_sources(
    *,
    hits: Sequence[LibraryRetrievalHit],
    candidates: Sequence[LibrarySearchCandidate],
    selection: LibrarySelection,
    policy: RetrievalPolicy,
    owner_user_id: str,
    reranker_scores: Mapping[UUID, float],
    capture_window: bool = False,
) -> tuple[LibrarySource, ...]:
    by_version = {candidate.version_id: candidate for candidate in candidates}
    selected: list[LibrarySource] = []
    seen_points: set[tuple[UUID, int]] = set()
    for hit in hits:
        payload = hit.payload
        try:
            version_id = UUID(str(payload["version_id"]))
            resource_id = UUID(str(payload["resource_id"]))
            chunk_index = payload["chunk_index"]
            text = payload["text"]
            text_digest = payload["text_digest"]
            course_ref = payload["course_ref"]
            chapter_ref = payload.get("chapter_ref")
            page = payload.get("page")
        except (KeyError, TypeError, ValueError) as error:
            raise LibraryRetrievalUnavailable("library search returned invalid provenance") from error
        # Display only (T19 review): outside the provenance ``try`` on purpose.
        # A bad title or an unknown component drops that field, never the
        # point or the question; ids, refs and the digest stay fail-closed.
        display = _payload_display_metadata(payload)
        candidate = by_version.get(version_id)
        collection_name = hit.collection_name
        if candidate is None:
            raise LibraryRetrievalUnavailable("library search returned invalid provenance")
        if candidate.index_profile == HYBRID_INDEX_PROFILE and isinstance(hit, HybridFusedSearchHit):
            expected_collection = _HYBRID_COLLECTIONS[candidate.scope]
            dense_score = _finite_score(hit.dense_score, field="hybrid dense score", required=False)
            sparse_score = _finite_score(hit.sparse_score, field="hybrid sparse score", required=False)
            fused_rank_score = _finite_score(hit.fused_rank_score, field="hybrid fused rank", required=True)
            if (
                (dense_score is not None and not -1.0 <= dense_score <= 1.0)
                or (sparse_score is not None and sparse_score < 0)
                or dense_score is None and sparse_score is None
            ):
                raise LibraryRetrievalUnavailable("library search returned invalid provenance")
            hit_basis = getattr(hit, "score_basis", "rrf-v1")
            # rrf-v1 is a reciprocal rank in (0, 1]; weighted-v1 is the
            # BGE-M3 weighted score sum, positive and not bounded by 1.
            if fused_rank_score is None or fused_rank_score <= 0 or (hit_basis == "rrf-v1" and fused_rank_score > 1.0):
                raise LibraryRetrievalUnavailable("library search returned invalid provenance")
            if hit_basis not in HYBRID_SCORE_BASES or payload.get("index_profile") != HYBRID_INDEX_PROFILE:
                raise LibraryRetrievalUnavailable("library search returned invalid provenance")
            score_basis: Literal["rrf-v1", "weighted-v1"] = hit_basis
            collection_policy_version: Literal["hybrid-v1"] = "hybrid-v1"
        else:
            raise LibraryRetrievalUnavailable("library search returned invalid provenance")
        if (
            candidate.resource_id != resource_id
            or candidate.course_ref not in {entry.course_ref for entry in selection.course_entries}
            or candidate.course_ref != course_ref
            or candidate.chapter_ref != chapter_ref
            or candidate.scope not in {"private", "public"}
            or not isinstance(chunk_index, int)
            or isinstance(chunk_index, bool)
            or chunk_index < 0
            or not isinstance(text, str)
            or not text.strip()
            or not isinstance(text_digest, str)
            or len(text_digest) != 64
            or any(character not in "0123456789abcdef" for character in text_digest)
            or sha256(text.encode("utf-8")).hexdigest() != text_digest
            or (page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 0))
            or not isinstance(hit.id, UUID)
            or collection_name != expected_collection
        ):
            raise LibraryRetrievalUnavailable("library search returned invalid provenance")
        try:
            page_metadata = read_chunk_page_metadata(payload)
        except LibraryConflict:
            raise LibraryRetrievalUnavailable("library search returned invalid page provenance") from None
        payload_owner = payload.get("owner_user_id")
        if candidate.scope == "private" and payload_owner != owner_user_id:
            raise LibraryRetrievalUnavailable("library search returned invalid provenance")
        if candidate.scope == "public" and payload_owner is not None:
            raise LibraryRetrievalUnavailable("library search returned invalid provenance")
        reranker_score = reranker_scores.get(hit.id)
        if not capture_window and policy.min_reranker_relevance is not None:
            if reranker_score is None:
                raise LibraryRetrievalUnavailable("calibrated retrieval requires reranker scores")
            if reranker_relevance_from_raw_score(reranker_score) < policy.min_reranker_relevance:
                continue
        point = (version_id, chunk_index)
        if point in seen_points:
            continue
        if capture_window:
            if len(selected) >= 50:
                raise LibraryRetrievalUnavailable("library capture candidate limit is invalid")
            # Bind exactly the bytes scored by the reranker; trimming would
            # make the copied text disagree with its original payload digest.
            bounded = text
        else:
            if len(selected) >= policy.max_sources:
                break
            # Copied whole: no token budget cuts a kept source (2026-11-02).
            bounded = text.strip()
        seen_points.add(point)
        selected.append(LibrarySource(
            label=f"S{len(selected) + 1}", resource_id=resource_id,
            version_id=version_id, course_ref=course_ref, chapter_ref=chapter_ref,
            scope=candidate.scope, owner_user_id=owner_user_id if candidate.scope == "private" else None,
            point_id=hit.id, collection_name=collection_name,
            chunk_index=chunk_index, page=page, pages=page_metadata.pages,
            source_spans=page_metadata.source_spans, score=dense_score, text=bounded,
            text_digest=text_digest, reranker_score=reranker_score,
            chapter_title=candidate.chapter_title,
            native_lms_course_id=candidate.native_lms_course_id,
            native_lms_lesson_id=candidate.native_lms_lesson_id,
            reranker_relevance=(
                reranker_relevance_from_raw_score(reranker_score)
                if reranker_score is not None
                else None
            ),
            reranker_relevance_transform="sigmoid-v1" if reranker_score is not None else None,
            sparse_score=sparse_score, fused_rank_score=fused_rank_score,
            score_basis=score_basis, collection_policy_version=collection_policy_version,
            **display,
        ))
    return tuple(selected)


def _trace_uuid(value: object) -> UUID | None:
    try:
        return value if isinstance(value, UUID) else UUID(str(value)) if value is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


def _trace_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _trace_score(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(float(value)):
        return None
    return float(value)


def _trace_hit_identity(hit: object) -> dict[str, object]:
    """The provenance a trace needs from one hit's payload; never raises."""

    payload = getattr(hit, "payload", None)
    payload = payload if isinstance(payload, Mapping) else {}
    pages = payload.get("pages")
    return {
        "point_id": _trace_uuid(getattr(hit, "id", None)),
        "resource_id": _trace_uuid(payload.get("resource_id")),
        "version_id": _trace_uuid(payload.get("version_id")),
        "chunk_index": _trace_int(payload.get("chunk_index")),
        "page": _trace_int(payload.get("page")),
        "pages": (
            tuple(item for item in pages if _trace_int(item) is not None)
            if isinstance(pages, (list, tuple)) else None
        ),
    }


def _drop_reason(
    hit: object, *, kept_after_rerank: set[UUID], reranked: bool, policy: RetrievalPolicy,
    reranker_scores: Mapping[UUID, float], seen_chunks: set[tuple[object, object]],
    near_duplicate_ids: frozenset[UUID] = frozenset(),
) -> str:
    """Why a candidate did not become a source, re-read from the same rules.

    It mirrors ``_authorized_sources``' order of checks (score floor,
    reranker floor, duplicate chunk) without deciding anything itself.
    """

    hit_id = getattr(hit, "id", None)
    if reranked and hit_id in near_duplicate_ids:
        return "duplicate"
    if reranked and hit_id not in kept_after_rerank:
        return "keep_limit"
    score = reranker_scores.get(hit_id) if isinstance(hit_id, UUID) else None
    if (
        policy.min_reranker_relevance is not None and score is not None
        and reranker_relevance_from_raw_score(score) < policy.min_reranker_relevance
    ):
        return "threshold"
    identity = _trace_hit_identity(hit)
    if (identity["version_id"], identity["chunk_index"]) in seen_chunks:
        return "duplicate"
    return "other"


def retrieval_trace_facts(
    *,
    hits: Sequence[LibraryRetrievalHit],
    processed: PostProcessedSearchHits,
    sources: Sequence[LibrarySource],
    policy: RetrievalPolicy,
    candidate_limit: int = DEFAULT_RERANK_CANDIDATES,
    extra_reranker_scores: Sequence[Mapping[UUID, float]] = (),
    decided_by: Mapping[UUID, str] | None = None,
) -> RetrievalTraceFacts | None:
    """Project one finished retrieval for the trace; ``None`` on any surprise.

    Pure and read-only: it reads the search hits, the reranker's scores and
    kept order, and the final sources, and decides nothing.  Ranking and
    source selection have already happened when it runs.

    Plan 2026-11-19 (4.1): with extra searches (the rewrite, sub-questions) a
    kept candidate carries the score of the search that decided it, read from
    its final source, and ``decided_by`` names that search; a candidate is a
    ``threshold`` drop only when every search scored it below the floor; and a
    source only an extra search found is recorded too.
    """

    try:
        limit = candidate_limit if isinstance(candidate_limit, int) and not isinstance(candidate_limit, bool) else DEFAULT_RERANK_CANDIDATES
        limit = max(1, min(limit, MAX_RERANK_CANDIDATES))
        ordered = tuple(hits)
        search = tuple(
            SearchCandidateFact(
                rank=rank,
                vector_score=_trace_score(getattr(hit, "dense_score", None)),
                sparse_score=_trace_score(getattr(hit, "sparse_score", None)),
                fused_rank_score=_trace_score(getattr(hit, "fused_rank_score", None)),
                chunk_text=(lambda text: text if isinstance(text, str) else None)(getattr(hit, "payload", {}).get("text")),
                **_trace_hit_identity(hit),
            )
            for rank, hit in enumerate(ordered[:limit], start=1)
        )
        selected = {source.point_id: index for index, source in enumerate(sources, start=1)}
        window = tuple(processed.rerank_window)
        scores = processed.reranker_scores
        final = {source.point_id: source for source in sources}
        origins = decided_by or {}
        # The best score any search gave a point decides whether the floor dropped it.
        best_scores: dict[object, float] = dict(scores)
        for extra in extra_reranker_scores:
            for point_id, value in extra.items():
                if point_id not in best_scores or value > best_scores[point_id]:
                    best_scores[point_id] = value
        rerank: list[RerankCandidateFact] = []
        if window and scores:
            rank_of = {getattr(hit, "id", None): rank for rank, hit in enumerate(ordered, start=1)}
            by_score = sorted(range(len(window)), key=lambda index: (-scores.get(window[index].id, float("-inf")), index))
            rerank_rank = {window[index].id: position for position, index in enumerate(by_score, start=1)}
            kept_after_rerank = {hit.id for hit in processed.hits}
            seen_chunks: set[tuple[object, object]] = set()
            for index in by_score:
                hit = window[index]
                identity = _trace_hit_identity(hit)
                kept = hit.id in selected
                score = final[hit.id].reranker_score if kept else scores.get(hit.id)
                rerank.append(RerankCandidateFact(
                    rank=rank_of.get(hit.id, index + 1),
                    rerank_rank=rerank_rank.get(hit.id),
                    decision="kept" if kept else "dropped",
                    drop_reason=None if kept else _drop_reason(
                        hit, kept_after_rerank=kept_after_rerank, reranked=True, policy=policy,
                        reranker_scores=best_scores, seen_chunks=seen_chunks,
                        near_duplicate_ids=getattr(processed, "near_duplicate_ids", frozenset()),
                    ),
                    selected_rank=selected.get(hit.id),
                    reranker_score=_trace_score(score),
                    reranker_relevance=reranker_relevance_from_raw_score(score) if _trace_score(score) is not None else None,
                    point_id=identity["point_id"], resource_id=identity["resource_id"],
                    version_id=identity["version_id"], chunk_index=identity["chunk_index"], page=identity["page"],
                    decided_by=origins.get(hit.id) if kept else None,
                ))
                if kept:
                    # ``_authorized_sources`` remembers only a chunk it selected.
                    seen_chunks.add((identity["version_id"], identity["chunk_index"]))
            in_window = {hit.id for hit in window}
            for offset, source in enumerate((s for s in sources if s.point_id not in in_window), start=1):
                rerank.append(RerankCandidateFact(
                    rank=len(ordered) + offset, rerank_rank=None, decision="kept",
                    selected_rank=selected.get(source.point_id),
                    reranker_score=_trace_score(source.reranker_score),
                    reranker_relevance=(
                        reranker_relevance_from_raw_score(source.reranker_score)
                        if _trace_score(source.reranker_score) is not None else None
                    ),
                    point_id=source.point_id, resource_id=source.resource_id, version_id=source.version_id,
                    chunk_index=source.chunk_index, page=source.page, decided_by=origins.get(source.point_id),
                ))
            rerank.sort(key=lambda item: item.rank)
        neighbors = tuple(
            NeighborMergeFact(
                selected_rank=rank, seed_chunk_index=source.chunk_index, chunk_indexes=tuple(source.chunk_indexes),
                point_id=source.point_id, resource_id=source.resource_id, version_id=source.version_id,
            )
            for rank, source in enumerate(sources, start=1)
            if len(source.chunk_indexes) > 1
        )
        return RetrievalTraceFacts(
            search_candidate_count=len(ordered), search=search, rerank=tuple(rerank), neighbors=neighbors,
        )
    except Exception:
        return None


def _payload_display_metadata(payload: Mapping[str, object]) -> dict[str, str | None]:
    """The display fields of one point (M13 T19), ``None`` when absent.

    A version-1 point has only ``source_name``; a version-2 point adds the LMS
    titles and component.  A blank value reads as absent.  A value of the
    wrong type or length, or a component outside ``LMS_RESOURCE_COMPONENTS``
    (say one the database CHECK learnt first), is shown as absent too: no
    filter, authorization or provenance check reads these fields, so they must
    not fail a question (T19 review).  One text-free metric counts the drops.
    """

    fields: dict[str, str | None] = {}
    dropped = 0
    for key in ("source_name", "resource_title", "lesson_title", "course_title", "component"):
        value = payload.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            fields[key] = None
        elif not isinstance(value, str) or len(value.strip()) > _MAX_SOURCE_DISPLAY_CHARS:
            fields[key] = None
            dropped += 1
        else:
            fields[key] = value.strip()
    if fields["component"] is not None and fields["component"] not in LMS_RESOURCE_COMPONENTS:
        fields["component"] = None
        dropped += 1
    if dropped:
        log_metric(
            "qdrant_search", provider="qdrant", error_code="library_display_metadata_invalid", count=dropped,
        )
    return fields


def _defer_concentrated_page_hits(
    hits: Sequence[LibraryRetrievalHit], *, max_sources_per_page: int
) -> tuple[LibraryRetrievalHit, ...]:
    """Prefer distinct immutable pages while retaining same-page backfill.

    This intentionally makes no provenance or authorization decision.  The
    normal source validator still rejects malformed payloads and duplicates.
    A hit with an absent/invalid page remains in its original rank position so
    this optional presentation policy cannot hide a server-contract failure.
    """

    if not isinstance(max_sources_per_page, int) or isinstance(max_sources_per_page, bool) or max_sources_per_page < 1:
        raise LibraryConflict("library page diversity limit is invalid")
    preferred: list[LibraryRetrievalHit] = []
    deferred: list[LibraryRetrievalHit] = []
    per_page: dict[tuple[str, str, int], int] = {}
    for hit in hits:
        payload = hit.payload if isinstance(hit, HybridFusedSearchHit) else None
        if not isinstance(payload, Mapping):
            preferred.append(hit)
            continue
        page = payload.get("page")
        resource_id = payload.get("resource_id")
        version_id = payload.get("version_id")
        if (
            not isinstance(page, int)
            or isinstance(page, bool)
            or page < 0
            or not isinstance(resource_id, (str, UUID))
            or not isinstance(version_id, (str, UUID))
        ):
            preferred.append(hit)
            continue
        key = (str(resource_id), str(version_id), page)
        count = per_page.get(key, 0)
        if count < max_sources_per_page:
            preferred.append(hit)
            per_page[key] = count + 1
        else:
            deferred.append(hit)
    return tuple((*preferred, *deferred))


def _hit_text(hit: LibraryRetrievalHit) -> str:
    value = hit.payload.get("text")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("rerank hit has no bounded text")
    return value


def _manifest_adjacent_neighbors(
    *,
    seeds: Sequence[LibraryRetrievalHit],
    neighbors: Sequence[LibraryAdjacentChunk],
) -> dict[UUID, tuple[LibraryAdjacentChunk, ...]]:
    """Accept only true manifest-adjacent points, never same-version guesses.

    Returns each seed's proven neighbours, keyed by the seed's point id, in
    chunk order.  A physical chunk can border two seeds (chunks 0 and 2 both
    surround chunk 1).  It is listed under both; the merge gives its text to
    the higher-ranked source only.
    """

    by_seed: dict[UUID, list[LibraryAdjacentChunk]] = {}
    seen: set[UUID] = set()
    for neighbor in neighbors:
        if (
            not isinstance(neighbor, LibraryAdjacentChunk)
            or not isinstance(neighbor.id, UUID)
            or neighbor.id in seen
        ):
            raise ValueError("invalid neighbor point")
        payload = neighbor.payload
        if not isinstance(payload, Mapping):
            raise ValueError("invalid neighbor payload")
        try:
            version_id = str(payload["version_id"])
            resource_id = str(payload["resource_id"])
            course_ref = payload["course_ref"]
            scope = payload["scope"]
            index = payload["chunk_index"]
            manifest_digest = payload["extraction_manifest_digest"]
        except (KeyError, TypeError) as error:
            raise ValueError("neighbor lacks immutable manifest provenance") from error
        if (
            not isinstance(index, int)
            or isinstance(index, bool)
            or not isinstance(manifest_digest, str)
            or len(manifest_digest) != 64
            or any(character not in "0123456789abcdef" for character in manifest_digest)
        ):
            raise ValueError("neighbor manifest provenance is invalid")
        matches = 0
        for seed in seeds:
            seed_payload = seed.payload
            if (
                str(seed_payload.get("version_id")) == version_id
                and str(seed_payload.get("resource_id")) == resource_id
                and seed_payload.get("course_ref") == course_ref
                and seed_payload.get("scope") == scope
                and seed_payload.get("extraction_manifest_digest") == manifest_digest
                and isinstance(seed_payload.get("chunk_index"), int)
                and abs(index - seed_payload["chunk_index"]) == 1
                and (not seed.collection_name or neighbor.collection_name == seed.collection_name)
            ):
                by_seed.setdefault(seed.id, []).append(neighbor)
                matches += 1
        if matches < 1:
            raise ValueError("neighbor is not manifest-adjacent")
        seen.add(neighbor.id)
    return {
        seed_id: tuple(sorted(items, key=lambda item: item.payload["chunk_index"]))
        for seed_id, items in by_seed.items()
    }


def _verified_context_neighbor(
    *, source: LibrarySource, neighbor: LibraryAdjacentChunk, owner_user_id: str,
) -> tuple[int, str, ChunkPageMetadata]:
    """Re-prove a neighbour against its already-authorized source.

    The source passed the full lease/selection/owner check in
    ``_authorized_sources``; a neighbour may enter its text only when it is the
    same immutable version, resource, course, chapter, scope, owner and
    physical collection, one chunk away, with intact text provenance.
    """

    payload = neighbor.payload
    try:
        if not isinstance(payload, Mapping) or not isinstance(neighbor.id, UUID):
            raise ValueError
        version_id = UUID(str(payload["version_id"]))
        resource_id = UUID(str(payload["resource_id"]))
        index = payload["chunk_index"]
        text = payload["text"]
        text_digest = payload["text_digest"]
    except (KeyError, TypeError, ValueError):
        raise LibraryRetrievalUnavailable("library neighbor returned invalid provenance") from None
    owner = payload.get("owner_user_id")
    if (
        neighbor.collection_name != source.collection_name
        or version_id != source.version_id
        or resource_id != source.resource_id
        or payload.get("course_ref") != source.course_ref
        or payload.get("chapter_ref") != source.chapter_ref
        or payload.get("scope") != source.scope
        or (source.scope == "private" and owner != owner_user_id)
        or (source.scope == "public" and owner is not None)
        or (
            source.collection_policy_version == "hybrid-v1"
            and payload.get("index_profile") != HYBRID_INDEX_PROFILE
        )
        or not isinstance(index, int)
        or isinstance(index, bool)
        or abs(index - source.chunk_index) != 1
        or not isinstance(text, str)
        or not text.strip()
        or not isinstance(text_digest, str)
        or len(text_digest) != 64
        or any(character not in "0123456789abcdef" for character in text_digest)
        or sha256(text.encode("utf-8")).hexdigest() != text_digest
    ):
        raise LibraryRetrievalUnavailable("library neighbor returned invalid provenance")
    try:
        metadata = read_chunk_page_metadata(payload)
    except LibraryConflict:
        raise LibraryRetrievalUnavailable("library neighbor returned invalid page provenance") from None
    return index, text.strip(), metadata


def _chunk_overlap(first: str, second: str) -> int:
    """Length of the longest suffix of ``first`` that is a prefix of ``second``.

    The chunker cuts consecutive chunks with an overlap; merging them naively
    would repeat that text.  A prefix function over ``second`` + sentinel +
    the tail of ``first`` finds it in linear time; the result is re-checked,
    so a sentinel that also occurs in the text can only lower it to 0.
    """

    if not first or not second:
        return 0
    window = first[-len(second):]
    combined = second + "\x00" + window
    prefix = [0] * len(combined)
    for position in range(1, len(combined)):
        length = prefix[position - 1]
        while length and combined[position] != combined[length]:
            length = prefix[length - 1]
        if combined[position] == combined[length]:
            length += 1
        prefix[position] = length
    overlap = min(prefix[-1], len(second), len(first))
    return overlap if overlap and first.endswith(second[:overlap]) else 0


def _merged_page_metadata(parts: Sequence[MergedChunkPart]) -> ChunkPageMetadata:
    """Pages (a range) and coalesced spans of every chunk merged into a source."""

    pages = tuple(sorted({page for part in parts for page in part.pages}))
    page = pages[0] if len(pages) == 1 else None
    spans: list[SourceSpan] = []
    if parts and all(part.source_spans for part in parts):
        for span in sorted((span for part in parts for span in part.source_spans), key=lambda item: (item.start, item.end)):
            if spans and span.start <= spans[-1].end and span.page == spans[-1].page:
                last = spans[-1]
                spans[-1] = SourceSpan(page=last.page, start=last.start, end=max(last.end, span.end))
            else:
                spans.append(span)
    try:
        return normalize_chunk_page_metadata(
            page=page, pages=pages, source_spans=[span.as_dict() for span in spans] if spans else None,
        )
    except LibraryConflict:
        # Spans from different chunks that cannot be stated as one ordered,
        # non-overlapping list are dropped; the page range itself is exact.
        return normalize_chunk_page_metadata(page=page, pages=pages)


def _merge_neighbor_context(
    *,
    sources: Sequence[LibrarySource],
    neighbors: Mapping[UUID, Sequence[LibraryAdjacentChunk]],
    owner_user_id: str,
) -> tuple[LibrarySource, ...]:
    """Merge each kept source's adjacent chunks into its own text and label.

    Small-to-big (the user's decision, M13 T18): the source keeps its label,
    rank, point and scores; its text becomes before + source + after in
    manifest order, with the chunker's overlap removed, and its pages become
    the range of every merged chunk.  A chunk that is itself a kept source, or
    that an earlier (higher-ranked) source already took, is never repeated.
    Neighbours are merged whole: there is no token budget (owner,
    2026-11-02).
    """

    if not neighbors or not sources:
        return tuple(sources)
    occupied = {(source.version_id, source.chunk_index) for source in sources}
    merged_sources: list[LibrarySource] = []
    for source in sources:
        before: tuple[int, str, ChunkPageMetadata] | None = None
        after: tuple[int, str, ChunkPageMetadata] | None = None
        for neighbor in neighbors.get(source.point_id, ()):
            index, text, metadata = _verified_context_neighbor(
                source=source, neighbor=neighbor, owner_user_id=owner_user_id,
            )
            if (source.version_id, index) in occupied:
                continue
            if index == source.chunk_index - 1:
                before = (index, text, metadata)
            else:
                after = (index, text, metadata)
        if before is None and after is None:
            merged_sources.append(source)
            continue
        core = source.text
        after_text = ""
        after_joined_by_overlap = False
        if after is not None:
            overlap = _chunk_overlap(core, after[1])
            after_joined_by_overlap = overlap >= _MIN_MERGE_OVERLAP_CHARS
            portion = after[1][overlap:] if after_joined_by_overlap else after[1]
            after_text = portion if portion.strip() else ""
            if after_text:
                occupied.add((source.version_id, after[0]))
        before_text = ""
        before_joined_by_overlap = False
        if before is not None:
            overlap = _chunk_overlap(before[1], core)
            before_joined_by_overlap = overlap >= _MIN_MERGE_OVERLAP_CHARS
            portion = before[1][: len(before[1]) - overlap] if before_joined_by_overlap else before[1]
            before_text = portion if portion.strip() else ""
            if before_text:
                occupied.add((source.version_id, before[0]))
        if not before_text and not after_text:
            merged_sources.append(source)
            continue
        parts: list[MergedChunkPart] = []
        text = ""
        if before_text and before is not None:
            text = before_text if before_joined_by_overlap else before_text + "\n"
            parts.append(MergedChunkPart(
                chunk_index=before[0], start=0, end=len(before_text), page=before[2].page,
                pages=before[2].pages, source_spans=before[2].source_spans,
            ))
        core_start = len(text)
        text += core
        parts.append(MergedChunkPart(
            chunk_index=source.chunk_index, start=core_start, end=len(text), page=source.page,
            pages=source.pages or (), source_spans=source.source_spans,
        ))
        if after_text and after is not None:
            if not after_joined_by_overlap:
                text += "\n"
            after_start = len(text)
            text += after_text
            parts.append(MergedChunkPart(
                chunk_index=after[0], start=after_start, end=len(text), page=after[2].page,
                pages=after[2].pages, source_spans=after[2].source_spans,
            ))
        metadata = _merged_page_metadata(parts)
        merged_sources.append(replace(
            source, text=text, page=metadata.page, pages=metadata.pages,
            source_spans=metadata.source_spans, merged_parts=tuple(parts),
        ))
    return tuple(merged_sources)


def encode_untrusted_text(text: str) -> str:
    """The exact form a question takes inside a prompt's question block (public, plan 2026-11-19, 4.2)."""

    return _encode_untrusted(text)


def _encode_untrusted(text: str) -> str:
    """Encode user/source data so it cannot close a prompt delimiter or label."""
    encoded = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
    return (
        encoded.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("[", "\\u005b")
        .replace("]", "\\u005d")
        .replace("&", "\\u0026")
    )


def _instructions(language: str, *, has_image: bool = False) -> str:
    """The v9 sourced-answer contract; a separate educational image policy.

    v9 asks for a complete, detailed answer to every part of the question
    from the sources; every v8 citation and safety rule is unchanged.  The
    texts live in ``scr/shared/prompts/answer.py``.
    """
    if language == "ar":
        template = answer_prompts.SOURCED_AR
        unsupported = answer_prompts.UNSUPPORTED_IMAGE_AR if has_image else answer_prompts.UNSUPPORTED_AR
    else:
        template = answer_prompts.SOURCED_EN
        unsupported = answer_prompts.UNSUPPORTED_IMAGE_EN if has_image else answer_prompts.UNSUPPORTED_EN
    return render(template, unsupported=unsupported)


def _outside_sources_instructions(language: str, *, service_lead: bool = False) -> str:
    """The general-knowledge contract (``scr/shared/prompts/outside.py``).

    ``service_lead`` (owner, 2026-11-19): the service writes the "not in the
    chosen material" line, so the model is not asked for its own.
    """
    if language not in {"ar", "en"}:
        raise LibraryConflict("outside-sources language is invalid")
    return outside_prompts.STUDY_INTENT + (
        outside_prompts.GENERAL_AFTER_SERVICE_LEAD if service_lead else outside_prompts.GENERAL
    )


def _shared_prompt_contract_members() -> dict[str, object]:
    """Contract members both prompt systems share (headers, declaration, routing)."""
    return {
        "history_representation": "escaped-conversation-json-v1",
        "source_header": {
            "shape": SOURCE_PROMPT_HEADER_SHAPE,
            "max_title_chars": _MAX_HEADER_TITLE_CHARS,
            "slide_suffixes": list(_SLIDE_FILE_SUFFIXES),
            "pageless_components": sorted(_PAGELESS_COMPONENTS),
            "page_base": _DISPLAY_PAGE_BASE,
            "separator": _SOURCE_HEADER_SEPARATOR,
        },
        "outside_sources": {
            "declarations": dict(OUTSIDE_SOURCES_DECLARATIONS),
            "rule": OUTSIDE_SOURCES_RULE,
            "separator": OUTSIDE_SOURCES_SEPARATOR,
        },
    }


def source_grounded_v10_prompt_contract_evidence() -> Mapping[str, str]:
    """Text-free identity of the v10 contract (answer, outside, chat and plan).

    Separate from the v9 digest, which stays byte-identical: a changed v10
    section, reminder, plan instruction or plan schema cannot reuse a label.
    """
    canonical = json.dumps(
        {
            "prompt_version": answer_prompts.V10_VERSION,
            "system": answer_prompts.V10_SYSTEM,
            "question": answer_prompts.V10_QUESTION,
            "plan_block": answer_prompts.V10_PLAN_BLOCK,
            "reminder": answer_prompts.V10_REMINDER,
            "current_question_position": "final-user-suffix-before-reminder",
            "outside_sources_prompt": {"system": outside_prompts.V10_SYSTEM, "reminder": outside_prompts.V10_REMINDER},
            "chat": {"version": answer_prompts.CHAT_V10_VERSION, "system": answer_prompts.CHAT_V10},
            "plan": {
                "version": plan_prompts.VERSION,
                "instruction": plan_prompts.INSTRUCTION,
                "reminder": plan_prompts.REMINDER,
                "response_format": plan_prompts.response_format(),
            },
            **_shared_prompt_contract_members(),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        "prompt_version": answer_prompts.V10_VERSION,
        "prompt_contract_sha256": sha256(canonical.encode("utf-8")).hexdigest(),
    }


def prompt_contract_evidence(prompt_system: PromptSystem) -> Mapping[str, str]:
    """The contract identity of the active prompt system."""
    _validate_prompt_system(prompt_system)
    if prompt_system == "v10":
        return source_grounded_v10_prompt_contract_evidence()
    return source_grounded_prompt_contract_evidence()


def source_grounded_prompt_contract_evidence() -> Mapping[str, str]:
    """Return immutable, text-free identity for the source answer contract.

    Evaluation policy records this before a paid answer call.  The digest covers
    both supported language instructions and the version so a changed prompt
    cannot silently reuse a prior evaluation label.
    """

    canonical = json.dumps(
        {
            "prompt_version": SOURCE_GROUNDED_PROMPT_VERSION,
            "instructions": {"ar": _instructions("ar"), "en": _instructions("en")},
            "image_instructions": {
                "ar": _instructions("ar", has_image=True), "en": _instructions("en", has_image=True),
            },
            "history_representation": "escaped-conversation-json-v1",
            "current_question_position": "final-user-suffix",
            # Every value that changes what a header shows the model, not
            # only its hand-written shape label (T19 review): a changed cut,
            # fallback order, slide rule, pageless set or page base cannot
            # reuse an evaluation label.
            "source_header": {
                "shape": SOURCE_PROMPT_HEADER_SHAPE,
                "max_title_chars": _MAX_HEADER_TITLE_CHARS,
                "slide_suffixes": list(_SLIDE_FILE_SUFFIXES),
                "pageless_components": sorted(_PAGELESS_COMPONENTS),
                "page_base": _DISPLAY_PAGE_BASE,
                "separator": _SOURCE_HEADER_SEPARATOR,
            },
            "current_question_cite_reminder": _CITE_REMINDER,
            # v11 (plan 2026-11-08 A5): the rule that closes a text question's turn.
            "current_question_language_rule": {"ar": render_language_rule("ar"), "en": render_language_rule("en")},
            "outside_sources": {
                "instructions": {"ar": _outside_sources_instructions("ar"), "en": _outside_sources_instructions("en")},
                "instructions_after_service_lead": _outside_sources_instructions("en", service_lead=True),
                "declarations": dict(OUTSIDE_SOURCES_DECLARATIONS),
                "rule": OUTSIDE_SOURCES_RULE,
                "separator": OUTSIDE_SOURCES_SEPARATOR,
            },
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return {
        "prompt_version": SOURCE_GROUNDED_PROMPT_VERSION,
        "prompt_contract_sha256": sha256(canonical.encode("utf-8")).hexdigest(),
    }
