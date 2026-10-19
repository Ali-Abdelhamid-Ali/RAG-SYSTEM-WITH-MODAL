"""Single source of truth for every embedding batch ceiling.

Why this module exists
----------------------
Embedding batching was declared in four incompatible places:

* ``scr/helper/__init__.py`` published ``MAX_EMBEDDING_BATCH_SIZE`` (64) and
  two call sites honoured it.
* ``providers/BGEM3ModalProvider.py`` hardcoded ``batch_size=min(len(texts), 12)``,
  so the GPU path ran at roughly one sixth of the declared batch size.  That
  module has since been deleted outright: nothing imported it, it called Modal
  directly rather than through the signed gateway, and it carried no
  ``paid_call_guard``, making it the one embedding route that could spend
  budget without the fail-closed ledger seeing it.
* ``stores/library/pipeline.py`` hardcoded ``8`` for the hybrid profile even
  though the hybrid ceiling was ``MAX_INPUTS = 16``, so the paid
  hybrid path issued twice the gateway calls it needed to.  The semantic
  ingestion pair (``stores/library/semantic_ingestion.py`` and
  ``stores/documents/semantic_chunker.py``) restated the same ``8`` -- the
  chunker both as a default *and* as a hard cap -- and now derives it from
  ``hybrid_gateway_ceilings()`` here.
* No path bounded a batch by **tokens** at all, so a long chunk was silently
  truncated by the model at ``max_length`` while the Qdrant payload kept the
  full text.  That stores a vector for a prefix next to the whole chunk, which
  is a persistent retrieval-corruption bug no throughput test can see.

This module is the one declared ceiling.  Every provider and every pipeline
derives from it and none of them may carry a batch number of its own; a
repository test asserts that by parsing the sources.

The four independent ceilings
-----------------------------
A batch is admitted only if it is under **all** of these, so the smallest one
always wins.  They are independent, and which one binds depends on the text:

1. **Count** -- ``MAX_EMBEDDING_BATCH_TEXTS``, re-exported from
   ``scr.helper.MAX_EMBEDDING_BATCH_SIZE``.  This module adds no second count.
   The hybrid route declares a lower count of its own
   (``HYBRID_SERVICE_MAX_INPUTS``), and the lower of the two is used.

2. **Tokens** -- ``MAX_EMBEDDING_TOKENS_PER_TEXT`` is BGE-M3's own context,
   8192, the ``max_length`` every encode call in this repository passes.  A
   text above it would be truncated by the model rather than rejected, so it is
   refused here, before any dispatch.  This is the ceiling that actually
   protects correctness: a count-only limit admits a 20 000-token chunk, the
   model returns a vector for its first 8192 tokens, and that vector is then
   indexed beside the whole chunk's text.  ``MAX_EMBEDDING_BATCH_TOKENS``
   bounds the whole batch, so a batch of long texts holds *fewer* texts -- the
   point of bounding by tokens rather than by count.  Its default is derived
   from the byte envelope, in the counter's own unit; see the constant.

3. **Request bytes** -- ``MAX_EMBEDDING_REQUEST_BYTES`` is the signed service
   envelope ``scr.shared.service_auth.MAX_SIGNED_BODY_BYTES`` (96 KiB).  It is
   far below the gateway's own 10 MiB ``GATEWAY_MAX_REQUEST_BYTES`` and below
   the query service's 256 KiB, so on both paid paths the *signing* envelope is
   the smallest byte ceiling and it is the one that binds.  Bytes are measured
   on the exact compact UTF-8 body that is signed, never estimated, because for
   Arabic an estimate is wrong by a large factor.

4. **Timeout** -- a larger batch is a longer request.
   ``request_timeout_seconds`` times ``MIN_EMBEDDING_TOKENS_PER_SECOND`` caps
   the batch's token budget, so a caller running under a short search deadline
   automatically gets smaller batches than the worker running under the full
   gateway deadline.  ``MIN_EMBEDDING_TOKENS_PER_SECOND`` is a **declared
   conservative assumption, not a measurement**: GPU throughput cannot be
   measured from this repository without issuing a paid Modal call, and none
   was issued.  See the constant for the two requirements that pin it.

Which one actually binds was measured offline (planner + real provider + real
signing, ``httpx.MockTransport`` for the socket): for nominal 2800-character
chunks the **request-byte** ceiling binds first on both paid paths -- about 34
English or 19 Arabic texts per call -- while count and batch-tokens stay slack
and the deadline ceiling binds only on short-deadline search paths.  Calls per
document flattens well before that point, so the useful lever is not a bigger
count ceiling: it is removing the undeclared small ones, which is what this
module does.

Token counting
--------------
Counting belongs to ``scr.prompt_budget``, which publishes the exact
chat-template counter and ``CONSERVATIVE_TOKEN_COUNTER`` as its one sanctioned
fallback.  This module imports that counter and declares no third one.  The
BGE-M3 tokenizer is not available in the API image (``requirements-api.txt``
installs neither torch nor model weights), so the conservative UTF-8 bound is
what is used here.  It can only over-charge, never under-charge, so it can only
make a batch smaller or refuse a text the exact counter would have accepted --
never admit one the model would truncate.

Ordering
--------
Nothing here matches a vector to a text by position.  Callers hand over
``EmbeddingItem`` values carrying an explicit identifier, and
``embed_batched`` returns a mapping keyed by that identifier.  The plan may be
reordered, dispatched out of order, or split by a retry, and every vector still
lands on its own text.

Partial failure
---------------
``embed_batched`` retries only the failed portion.  A failed batch of n is
bisected and each half retried, so one bad item costs a bounded number of extra
calls instead of re-paying for the whole batch.  The retryable exception types
are supplied by the caller, which keeps a ledger refusal
(``PaidCallRefused``) out of the retry path: an exhausted budget must stop
work, not multiply it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Mapping, Sequence, TypeVar

from scr.helper import MAX_EMBEDDING_BATCH_SIZE, _integer
from scr.prompt_budget import CONSERVATIVE_TOKEN_COUNTER, TokenCounter
from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES


__all__ = [
    "MAX_EMBEDDING_BATCH_TEXTS",
    "MAX_EMBEDDING_TOKENS_PER_TEXT",
    "MAX_EMBEDDING_BATCH_TOKENS",
    "MAX_EMBEDDING_REQUEST_BYTES",
    "MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS",
    "DEFAULT_EMBEDDING_REQUEST_TIMEOUT_SECONDS",
    "EMBEDDING_CONNECT_TIMEOUT_SECONDS",
    "EMBEDDING_POOL_TIMEOUT_SECONDS",
    "MIN_EMBEDDING_TOKENS_PER_SECOND",
    "EMBEDDING_RETRY_MAX_DEPTH",
    "HYBRID_SERVICE_MAX_INPUTS",
    "HYBRID_SERVICE_MAX_REQUEST_BYTES",
    "HYBRID_SERVICE_MAX_TEXT_CHARACTERS",
    "EmbeddingBatchInvalid",
    "EmbeddingResultMismatch",
    "EmbeddingBatchCeilings",
    "EmbeddingItem",
    "dense_gateway_ceilings",
    "hybrid_gateway_ceilings",
    "local_encoder_ceilings",
    "plan_embedding_batches",
    "embed_batched",
    "ordered_results",
]


# --------------------------------------------------------------------------
# (1) Count.  ``scr.helper`` owns this value; it is re-exported, not re-declared.
# --------------------------------------------------------------------------
MAX_EMBEDDING_BATCH_TEXTS = MAX_EMBEDDING_BATCH_SIZE

# --------------------------------------------------------------------------
# (2) Tokens.
# --------------------------------------------------------------------------
# BGE-M3's own context.  ``BGE_MAX_LENGTH`` is the environment name the Modal
# provider already documented for operators, so it is kept.
MAX_EMBEDDING_TOKENS_PER_TEXT = _integer("BGE_MAX_LENGTH", 8_192)

# The whole-batch token ceiling, in the *counter's own unit*.
#
# Getting this unit wrong is the trap.  ``RAG_CHUNK_TOKENS`` (700) counts the
# chunker's regex word/punctuation runs; ``CONSERVATIVE_TOKEN_COUNTER`` counts
# UTF-8 bytes.  For one nominal English chunk those disagree by about 4x and
# for Arabic by about 7x, so a ceiling of ``batch x RAG_CHUNK_TOKENS`` measured
# with the byte counter would have cut the dense batch from the 34 texts it
# carries today to 15 -- making the paid path *slower* while claiming to speed
# it up.
#
# The tight, provable bound in the counter's unit is the signed request
# envelope: no BPE or sentence-piece tokenizer emits more tokens than input
# UTF-8 bytes, so a body of at most ``MAX_EMBEDDING_REQUEST_BYTES`` cannot
# carry more than that many conservative tokens.  The default is therefore
# derived from the byte envelope and never tightens it.
#
# GPU peak memory would be the ceiling that could justify tightening this --
# the query service encodes a whole batch at once, so its total tokens do bound
# the working set.
# That coefficient cannot be measured from this repository without issuing a
# paid Modal call, and none was issued, so it is left overridable rather than
# guessed: an operator with a recorded OOM sets ``MAX_EMBEDDING_BATCH_TOKENS``.
MAX_EMBEDDING_BATCH_TOKENS = _integer(
    "MAX_EMBEDDING_BATCH_TOKENS",
    MAX_SIGNED_BODY_BYTES,
    minimum=MAX_EMBEDDING_TOKENS_PER_TEXT,
)

# --------------------------------------------------------------------------
# (3) Request bytes.  The signed envelope is the smallest of the byte ceilings
# on every paid path, so it is the declared one.
# --------------------------------------------------------------------------
MAX_EMBEDDING_REQUEST_BYTES = MAX_SIGNED_BODY_BYTES

# --------------------------------------------------------------------------
# (4) Timeout.
# --------------------------------------------------------------------------
# The deployed gateway's own request deadline
# (``GATEWAY_REQUEST_TIMEOUT_SECONDS``, scr/gpu_modal/gateway/config.py).  A
# repository test asserts this mirror has not drifted from it.
MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS = _integer(
    "MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS", 660
)

# The transport read deadline one embedding request is given by default.  It
# is declared here, with the ceiling it feeds, so a provider does not carry a
# timeout number of its own.  It must stay inside the gateway's own deadline.
DEFAULT_EMBEDDING_REQUEST_TIMEOUT_SECONDS = _integer(
    "EMBEDDING_REQUEST_TIMEOUT_SECONDS", 120
)
if DEFAULT_EMBEDDING_REQUEST_TIMEOUT_SECONDS > MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS:
    raise RuntimeError(
        "EMBEDDING_REQUEST_TIMEOUT_SECONDS must not exceed "
        f"{MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS}"
    )

# Connection and pool deadlines for the same request, declared beside it.
EMBEDDING_CONNECT_TIMEOUT_SECONDS = _integer("EMBEDDING_CONNECT_TIMEOUT_SECONDS", 10)
EMBEDDING_POOL_TIMEOUT_SECONDS = _integer("EMBEDDING_POOL_TIMEOUT_SECONDS", 5)

# A declared conservative assumption, not a measurement.  No paid serving call
# was issued to calibrate it, so it is pinned by two stated requirements rather
# than chosen:
#
# 1. It must not tighten the envelope this system already enforces in
#    production.  At the default transport deadline it must admit a full signed
#    body, so ``rate >= MAX_EMBEDDING_REQUEST_BYTES / 120s = 819`` tokens/s.
# 2. It must stay far below any plausible serving rate, so that it still
#    over-reserves.  BGE-M3 is an encoder with no decode step, and the counter
#    charges UTF-8 bytes, which is several times the real token count; 1024
#    conservative tokens/s is well under the deployed GPU's real throughput.
#
# The consequence is that the deadline ceiling is slack for the worker's full
# request and binds on short-deadline search paths, which is the intent: a
# caller with ten seconds left must not start a batch it cannot finish.
# Raising it requires a recorded serving measurement, not a preference.
MIN_EMBEDDING_TOKENS_PER_SECOND = _integer("MIN_EMBEDDING_TOKENS_PER_SECOND", 1_024)

# How often a failing batch may be bisected.  Each level at most doubles the
# number of gateway calls for that one batch, and the ledger accounts per call,
# so the depth is bounded rather than open-ended.
EMBEDDING_RETRY_MAX_DEPTH = _integer("EMBEDDING_RETRY_MAX_DEPTH", 3, minimum=0)

# --------------------------------------------------------------------------
# Ceilings for the hybrid route.  ``/v1/hybrid/embeddings`` is served by the
# separately deployed query service (``scr/gpu_modal/query_path_inference``),
# which this process must not import (it pulls a web server into the API image).
# A repository test parses that service's ``max_inputs`` and
# ``MAX_MODEL_REQUEST_BYTES`` and asserts these never exceed them, so drift
# fails a test instead of producing gateway 400s under load.  The character
# ceiling has no serving counterpart; it only ever makes a batch smaller.
# --------------------------------------------------------------------------
HYBRID_SERVICE_MAX_INPUTS = 16
HYBRID_SERVICE_MAX_REQUEST_BYTES = 256 * 1024
HYBRID_SERVICE_MAX_TEXT_CHARACTERS = 64 * 1024


class EmbeddingBatchInvalid(ValueError):
    """A batch cannot be planned within the declared ceilings.

    Deliberately a plain ``ValueError`` subclass: this module stays free of
    ``scr.stores.library`` so the ceiling can be imported by any provider.
    Library callers translate it to ``LibraryConflict`` at their own boundary.
    """


class EmbeddingResultMismatch(EmbeddingBatchInvalid):
    """A provider's results did not cover the batch it was given.

    Separate from a planning refusal: a chunk that is too large is the
    caller's problem, while a short or duplicated response is the provider's.
    Callers that distinguish a client error from a dependency failure need to
    tell the two apart.
    """


@dataclass(frozen=True, slots=True)
class EmbeddingBatchCeilings:
    """The ceilings that apply to one embedding transport, smallest winning.

    ``max_request_bytes`` and ``max_total_characters`` are ``None`` for a
    transport that has neither, such as an in-process encoder.
    """

    max_texts: int
    max_batch_tokens: int
    max_tokens_per_text: int
    request_timeout_seconds: float
    max_request_bytes: int | None = None
    max_total_characters: int | None = None

    def __post_init__(self) -> None:
        if not 1 <= self.max_texts <= MAX_EMBEDDING_BATCH_TEXTS:
            raise EmbeddingBatchInvalid("embedding batch count ceiling is invalid")
        if not 1 <= self.max_tokens_per_text <= MAX_EMBEDDING_TOKENS_PER_TEXT:
            raise EmbeddingBatchInvalid("embedding per-text token ceiling is invalid")
        if not self.max_tokens_per_text <= self.max_batch_tokens <= MAX_EMBEDDING_BATCH_TOKENS:
            raise EmbeddingBatchInvalid("embedding batch token ceiling is invalid")
        if (
            not isinstance(self.request_timeout_seconds, (int, float))
            or isinstance(self.request_timeout_seconds, bool)
            or not 1 <= float(self.request_timeout_seconds) <= MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS
        ):
            raise EmbeddingBatchInvalid("embedding request timeout is invalid")
        if self.max_request_bytes is not None and not 1 <= self.max_request_bytes <= MAX_EMBEDDING_REQUEST_BYTES:
            raise EmbeddingBatchInvalid("embedding request byte ceiling is invalid")
        if self.max_total_characters is not None and self.max_total_characters < 1:
            raise EmbeddingBatchInvalid("embedding character ceiling is invalid")

    @property
    def timeout_token_budget(self) -> int:
        """Tokens a request can carry and still finish inside its deadline."""

        return max(
            self.max_tokens_per_text,
            int(MIN_EMBEDDING_TOKENS_PER_SECOND * float(self.request_timeout_seconds)),
        )

    @property
    def effective_batch_tokens(self) -> int:
        """The token ceiling actually applied: the smaller of (2) and (4)."""

        return min(self.max_batch_tokens, self.timeout_token_budget)


def dense_gateway_ceilings(
    *, request_timeout_seconds: float = DEFAULT_EMBEDDING_REQUEST_TIMEOUT_SECONDS
) -> EmbeddingBatchCeilings:
    """Ceilings for the signed dense ``/v1/embeddings`` gateway route."""

    return EmbeddingBatchCeilings(
        max_texts=MAX_EMBEDDING_BATCH_TEXTS,
        max_batch_tokens=MAX_EMBEDDING_BATCH_TOKENS,
        max_tokens_per_text=MAX_EMBEDDING_TOKENS_PER_TEXT,
        request_timeout_seconds=request_timeout_seconds,
        max_request_bytes=MAX_EMBEDDING_REQUEST_BYTES,
    )


def hybrid_gateway_ceilings(
    *, request_timeout_seconds: float = MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS
) -> EmbeddingBatchCeilings:
    """Ceilings for ``/v1/hybrid/embeddings``, inside the deployed service's own.

    The route sends at most ``HYBRID_SERVICE_MAX_INPUTS`` inputs and
    ``HYBRID_SERVICE_MAX_TEXT_CHARACTERS`` characters per request, so those win
    over the application-wide count ceiling.  The service's 256 KiB body limit
    does not win, because the signing envelope is smaller.
    """

    return EmbeddingBatchCeilings(
        max_texts=min(MAX_EMBEDDING_BATCH_TEXTS, HYBRID_SERVICE_MAX_INPUTS),
        max_batch_tokens=MAX_EMBEDDING_BATCH_TOKENS,
        max_tokens_per_text=MAX_EMBEDDING_TOKENS_PER_TEXT,
        request_timeout_seconds=request_timeout_seconds,
        max_request_bytes=min(MAX_EMBEDDING_REQUEST_BYTES, HYBRID_SERVICE_MAX_REQUEST_BYTES),
        max_total_characters=HYBRID_SERVICE_MAX_TEXT_CHARACTERS,
    )


def local_encoder_ceilings() -> EmbeddingBatchCeilings:
    """Ceilings for an in-process encoder: no request, so no byte ceiling.

    The timeout ceiling is still declared, at the full deadline, so the single
    ``effective_batch_tokens`` rule applies to every provider uniformly.
    """

    return EmbeddingBatchCeilings(
        max_texts=MAX_EMBEDDING_BATCH_TEXTS,
        max_batch_tokens=MAX_EMBEDDING_BATCH_TOKENS,
        max_tokens_per_text=MAX_EMBEDDING_TOKENS_PER_TEXT,
        request_timeout_seconds=MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
    )


@dataclass(frozen=True, slots=True)
class EmbeddingItem:
    """One text and the identifier its vector must come back on."""

    identifier: str
    text: str


ResultT = TypeVar("ResultT")


def _validated(items: Iterable[EmbeddingItem]) -> list[EmbeddingItem]:
    validated: list[EmbeddingItem] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, EmbeddingItem):
            raise EmbeddingBatchInvalid("embedding batch item is invalid")
        if not isinstance(item.identifier, str) or not item.identifier:
            raise EmbeddingBatchInvalid("embedding batch identifier is invalid")
        if item.identifier in seen:
            raise EmbeddingBatchInvalid("embedding batch identifiers must be unique")
        if not isinstance(item.text, str) or not item.text.strip():
            raise EmbeddingBatchInvalid("embedding chunk text is invalid")
        seen.add(item.identifier)
        validated.append(item)
    return validated


def plan_embedding_batches(
    items: Iterable[EmbeddingItem],
    *,
    ceilings: EmbeddingBatchCeilings,
    body_bytes: Callable[[Sequence[str]], int] | None = None,
    counter: TokenCounter = CONSERVATIVE_TOKEN_COUNTER,
) -> list[tuple[EmbeddingItem, ...]]:
    """Pack items into the largest batches every ceiling admits.

    Greedy and order-preserving: it never reorders inputs, and it never splits a
    text.  A single text that no batch could carry is refused here rather than
    truncated by the model or sent to be rejected by the gateway.

    ``body_bytes`` measures the exact body a provider would sign for a given
    list of texts.  Omit it only for a transport that sends no request.
    """

    validated = _validated(items)
    if ceilings.max_request_bytes is not None and body_bytes is None:
        raise EmbeddingBatchInvalid("a transported embedding batch must measure its body")
    token_budget = ceilings.effective_batch_tokens

    def fits(batch: list[EmbeddingItem], tokens: int, characters: int) -> bool:
        if len(batch) > ceilings.max_texts or tokens > token_budget:
            return False
        if ceilings.max_total_characters is not None and characters > ceilings.max_total_characters:
            return False
        if ceilings.max_request_bytes is not None:
            assert body_bytes is not None  # guarded above
            if body_bytes([item.text for item in batch]) > ceilings.max_request_bytes:
                return False
        return True

    batches: list[tuple[EmbeddingItem, ...]] = []
    current: list[EmbeddingItem] = []
    current_tokens = 0
    current_characters = 0
    for item in validated:
        tokens = counter.count(item.text)
        if tokens > ceilings.max_tokens_per_text:
            # The model would truncate this at ``max_length`` and return a
            # vector for a prefix, which would then be indexed beside the whole
            # chunk's text.  Refuse instead.
            raise EmbeddingBatchInvalid(
                "one extracted chunk exceeds the embedding model context"
            )
        characters = len(item.text)
        if not fits([item], tokens, characters):
            raise EmbeddingBatchInvalid(
                "one extracted chunk exceeds the embedding request budget"
            )
        if current and not fits(
            [*current, item], current_tokens + tokens, current_characters + characters
        ):
            batches.append(tuple(current))
            current, current_tokens, current_characters = [], 0, 0
        current.append(item)
        current_tokens += tokens
        current_characters += characters
    if current:
        batches.append(tuple(current))
    return batches


def _dispatch_batch(
    batch: tuple[EmbeddingItem, ...],
    *,
    dispatch: Callable[[tuple[EmbeddingItem, ...]], Sequence[ResultT]],
    retry_on: tuple[type[BaseException], ...],
    depth: int,
    on_dispatch: Callable[[tuple[EmbeddingItem, ...]], None] | None,
) -> dict[str, ResultT]:
    """Dispatch one batch, bisecting only the portion that actually failed."""

    try:
        if on_dispatch is not None:
            on_dispatch(batch)
        results = dispatch(batch)
        if len(results) != len(batch):
            raise EmbeddingResultMismatch("embedding provider returned an incomplete batch")
        # The provider has already ordered its response by the explicit index
        # the wire carries; the identifier is attached here so nothing
        # downstream depends on list position again.
        return {item.identifier: result for item, result in zip(batch, results, strict=True)}
    except retry_on:
        if len(batch) <= 1 or depth <= 0:
            raise
        middle = len(batch) // 2
        merged: dict[str, ResultT] = {}
        for half in (batch[:middle], batch[middle:]):
            merged.update(
                _dispatch_batch(
                    half,
                    dispatch=dispatch,
                    retry_on=retry_on,
                    depth=depth - 1,
                    on_dispatch=on_dispatch,
                )
            )
        return merged


def embed_batched(
    items: Iterable[EmbeddingItem],
    *,
    ceilings: EmbeddingBatchCeilings,
    dispatch: Callable[[tuple[EmbeddingItem, ...]], Sequence[ResultT]],
    body_bytes: Callable[[Sequence[str]], int] | None = None,
    counter: TokenCounter = CONSERVATIVE_TOKEN_COUNTER,
    retry_on: tuple[type[BaseException], ...] = (),
    retry_max_depth: int = EMBEDDING_RETRY_MAX_DEPTH,
    on_dispatch: Callable[[tuple[EmbeddingItem, ...]], None] | None = None,
    plan: Sequence[tuple[EmbeddingItem, ...]] | None = None,
) -> dict[str, ResultT]:
    """Embed every item in the largest admissible batches, keyed by identifier.

    Returns ``{identifier: result}``.  Position is never the key, so a
    reordered plan, an out-of-order dispatch, or a bisected retry cannot move
    one chunk's vector onto another chunk.

    ``retry_on`` names the exceptions worth retrying a *portion* of a batch
    for.  It defaults to none, and a ledger refusal must never be named in it.
    """

    validated = _validated(items)
    batches = (
        list(plan)
        if plan is not None
        else plan_embedding_batches(
            validated, ceilings=ceilings, body_bytes=body_bytes, counter=counter
        )
    )
    results: dict[str, ResultT] = {}
    for batch in batches:
        results.update(
            _dispatch_batch(
                batch,
                dispatch=dispatch,
                retry_on=retry_on,
                depth=retry_max_depth,
                on_dispatch=on_dispatch,
            )
        )
    missing = [item.identifier for item in validated if item.identifier not in results]
    if missing or len(results) != len(validated):
        raise EmbeddingResultMismatch("embedding results do not cover every input")
    return results


def ordered_results(
    items: Sequence[EmbeddingItem], results: Mapping[str, ResultT]
) -> list[ResultT]:
    """Read results back in input order *by identifier*, never by position."""

    return [results[item.identifier] for item in items]
