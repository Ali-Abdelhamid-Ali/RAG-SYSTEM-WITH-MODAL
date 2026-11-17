"""Single source of truth for the serving prompt budget.

Every prompt-budget decision in this repository must be derived from the
constants and counters published here.  No other module may declare its own
context-length, max-answer, template-overhead, or image-reserve value.

Why this module exists
----------------------
The serving context window was previously declared in five places with four
different values, and two mutually incompatible token estimators were compared
against the same nominal ceiling.  For Arabic the two estimators disagree by
roughly an order of magnitude (a word/punctuation regex count versus a UTF-8
byte bound), so the same prompt was accepted on one path and rejected on
another, and the word-count path could *underestimate* a real BPE prompt and
overflow the server.  That defect is specific to non-Latin scripts, which is
unacceptable for a bilingual Arabic/English assistant.

The deployed serving window
---------------------------
``SERVING_CONTEXT_TOKENS`` defaults to 32768 (owner, 2026-11-02; was 8192).
It must equal the window the generation server is launched with:

* The live generation app is ``rag-query-path-inference``
  (``scr/gpu_modal/query_path_inference/deployment.py``).
* That app launches SGLang with ``--context-length sglang_context_length``
  (``scr/gpu_modal/query_path_inference/runtime.py``), whose default is also
  32768 (``scr/gpu_modal/query_path_inference/config.py``); the override name
  is ``RAG_QUERY_SGLANG_CONTEXT_LENGTH``.

No prompt trimming
------------------
The owner's decision (2026-11-02): a prompt is never trimmed to a budget.
Every selected source goes to the model in full.  The only remaining check is
``check_prompt_fits_serving_window``: with the exact MedMo chat-template
counter it rejects a prompt that cannot fit (``PromptBudgetExceeded``); with
only the conservative UTF-8 byte bound it never rejects, because that bound
over-counts Arabic and English several-fold, and the caller records the
estimate instead.  The model server itself refuses a prompt that is really too
long, and that refusal ends as a terminal student failure.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Protocol, Sequence

from scr.helper import MEDMO_DEFAULT_MAX_NEW_TOKENS, _integer

# ``LibraryConflict`` is the established failure type for an invalid prompt
# fragment, and callers already catch it.  It is imported from
# ``scr.library_errors``, a leaf module with no first-party imports, rather
# than from ``scr.stores.library.contracts``: this module is technical
# infrastructure and must not import upward into a business slice.  The
# previous upward import closed the ``scr.prompt_budget <-> scr.stores``
# package cycle and made this module unimportable as the first import in a
# fresh interpreter.  ``scr.stores.library.contracts`` re-exports the same
# class objects, so every existing catcher is unaffected.
from scr.library_errors import LibraryConflict


__all__ = [
    "DEFAULT_SERVING_CONTEXT_TOKENS",
    "SERVING_CONTEXT_TOKENS",
    "MAX_ANSWER_TOKENS",
    "TEMPLATE_OVERHEAD_TOKENS",
    "MAX_TEMPLATE_OVERHEAD_TOKENS",
    "IMAGE_CONTEXT_RESERVE_TOKENS",
    "MEDMO_QWEN_MAX_PIXELS",
    "MEDMO_QWEN_PATCH_SIZE",
    "MEDMO_QWEN_MERGE_SIZE",
    "MEDMO_QWEN_MAX_VISUAL_TOKENS",
    "MEDMO_QWEN_VISUAL_FRAMING_TOKENS",
    "MEDMO_QWEN_VISUAL_CONTEXT_RESERVE",
    "MIN_SERVING_CONTEXT_TOKENS",
    "MAX_SERVING_CONTEXT_TOKENS",
    "TokenCounter",
    "ChatTemplateTokenCounter",
    "ConservativeUtf8TokenCounter",
    "CONSERVATIVE_TOKEN_COUNTER",
    "PromptBudgetExceeded",
    "truncate_to_token_budget",
    "prompt_envelope_tokens",
    "input_token_capacity",
    "assert_prompt_fits_serving_window",
    "PromptWindowCheck",
    "is_exact_token_counter",
    "check_prompt_fits_serving_window",
]


# --------------------------------------------------------------------------
# Window and reserves
# --------------------------------------------------------------------------

# Accepted bounds for a declared serving window.  These mirror the bounds the
# library context assembler has always validated, so a misconfigured
# environment fails at import rather than at dispatch.
MIN_SERVING_CONTEXT_TOKENS = 4_096
MAX_SERVING_CONTEXT_TOKENS = 65_536

# ``MEDMO_CONTEXT_LENGTH`` is the environment name operators already know.  Its
# default is the window the generation server is launched with
# (``RAG_QUERY_SGLANG_CONTEXT_LENGTH``); the two must stay equal.
DEFAULT_SERVING_CONTEXT_TOKENS = 32_768
SERVING_CONTEXT_TOKENS = _integer(
    "MEDMO_CONTEXT_LENGTH", DEFAULT_SERVING_CONTEXT_TOKENS, minimum=MIN_SERVING_CONTEXT_TOKENS
)
if SERVING_CONTEXT_TOKENS > MAX_SERVING_CONTEXT_TOKENS:
    raise RuntimeError(
        "MEDMO_CONTEXT_LENGTH must not exceed "
        f"{MAX_SERVING_CONTEXT_TOKENS}"
    )

# The completion half of the window.  ``scr/helper`` already owns this value
# and the serving config carries the same 2048 default, so it is re-exported
# rather than re-declared.
MAX_ANSWER_TOKENS = MEDMO_DEFAULT_MAX_NEW_TOKENS

# Chat-template framing cost, used *only* on the approximate fallback path.
# An exact counter renders the real template and must never have an estimate
# added to its result.
#
# Derivation (not an average of the three values that previously disagreed):
# the Qwen3 chat template emits a short role envelope per message plus one
# generation prompt.  Prompt history is independently capped at 20 prior
# messages, so with a system message and the current question the worst case is
# ~22 envelopes of a handful of tokens each plus the generation prompt, which
# 128 covers.  128 is also the value the library prompt builder has always
# validated and shipped.  The 1024 that used to sit in the orchestration graph
# had no derivation and no environment override; it was pure slack, and on the
# fallback path the UTF-8 byte bound already over-reserves several-fold.
MAX_TEMPLATE_OVERHEAD_TOKENS = 1_024
TEMPLATE_OVERHEAD_TOKENS = _integer(
    "MEDMO_TEMPLATE_TOKEN_RESERVE", 128, minimum=0
)
if TEMPLATE_OVERHEAD_TOKENS > MAX_TEMPLATE_OVERHEAD_TOKENS:
    raise RuntimeError(
        "MEDMO_TEMPLATE_TOKEN_RESERVE must not exceed "
        f"{MAX_TEMPLATE_OVERHEAD_TOKENS}"
    )


# Processor-derived visual reserve for one verified image.
#
# Read-only evidence from the served MedMO checkpoint (MedMO-8B-Next has the same processor):
# Qwen3VLProcessor / Qwen2VLImageProcessorFast, max_pixels=1,638,400,
# patch_size=16, merge_size=2.  The maximum visual token grid is therefore
# max_pixels / (patch_size ** 2 * merge_size ** 2) = 1,600.
#
# This replaces the flat 4096 that the orchestration graph used to reserve for
# the same model and the same single image.  4096 was not derived from the
# processor, and against an 8192 window it burned half the context.
MEDMO_QWEN_MAX_PIXELS = 1_638_400
#: The processor's floor (``preprocessor_config.json`` ``min_pixels``).
MEDMO_QWEN_MIN_PIXELS = 1_024
MEDMO_QWEN_PATCH_SIZE = 16
MEDMO_QWEN_MERGE_SIZE = 2
MEDMO_QWEN_MAX_VISUAL_TOKENS = MEDMO_QWEN_MAX_PIXELS // (
    MEDMO_QWEN_PATCH_SIZE**2 * MEDMO_QWEN_MERGE_SIZE**2
)
# A fixed allowance covers multimodal delimiters and processor-side framing.
# It is deliberately conservative; a durable compressed-image reference cannot
# promise an exact tokenizer result.
MEDMO_QWEN_VISUAL_FRAMING_TOKENS = 64
MEDMO_QWEN_VISUAL_CONTEXT_RESERVE = (
    MEDMO_QWEN_MAX_VISUAL_TOKENS + MEDMO_QWEN_VISUAL_FRAMING_TOKENS
)
IMAGE_CONTEXT_RESERVE_TOKENS = MEDMO_QWEN_VISUAL_CONTEXT_RESERVE


# --------------------------------------------------------------------------
# Counter seam
# --------------------------------------------------------------------------


class TokenCounter(Protocol):
    """A bounded token counter supplied by the serving model when available."""

    def count(self, text: str) -> int: ...


class ChatTemplateTokenCounter(TokenCounter, Protocol):
    """An exact serving-tokenizer counter for a complete message envelope."""

    def count_messages(self, messages: Sequence[tuple[str, str]]) -> int: ...


@dataclass(frozen=True, slots=True)
class ConservativeUtf8TokenCounter:
    """A safe upper bound when the serving tokenizer is not available.

    Byte-pair and sentence-piece tokenizers cannot emit more tokens than input
    UTF-8 bytes.  Counting bytes therefore intentionally over-reserves for
    Arabic, CJK, and no-whitespace strings instead of underestimating them.

    This is the *only* sanctioned fallback.  It is conservative by
    construction: for any text its count is greater than or equal to the exact
    tokenizer's count, so substituting it can only shrink what fits, never
    admit a prompt the exact counter would have rejected.
    """

    def count(self, text: str) -> int:
        if not isinstance(text, str):
            raise LibraryConflict("prompt text is invalid")
        return len(text.encode("utf-8"))


CONSERVATIVE_TOKEN_COUNTER = ConservativeUtf8TokenCounter()


class PromptBudgetExceeded(LibraryConflict):
    """A rendered prompt does not fit the proven serving window."""


def truncate_to_token_budget(text: str, budget: int, counter: TokenCounter) -> str:
    """Return the longest prefix of ``text`` that fits ``budget``.

    This is the single sanctioned truncation implementation.  It is
    counter-parameterised and rstrips each candidate *before* measuring, so the
    measured string is exactly the string returned.  Earlier copies measured an
    unstripped prefix and then returned a stripped one, which could return a
    string whose real cost had never been checked.
    """
    if budget <= 0:
        return ""
    if counter.count(text) <= budget:
        return text
    # Tokenizers can be non-monotonic around whitespace. Binary search gives a
    # bounded, deterministic prefix without pretending character count is a
    # token count.
    low, high, best = 0, len(text), ""
    while low <= high:
        middle = (low + high) // 2
        candidate = text[:middle].rstrip()
        if candidate and counter.count(candidate) <= budget:
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    return best


def prompt_envelope_tokens(
    messages: Sequence[tuple[str, str]],
    counter: TokenCounter,
    template_overhead_tokens: int = TEMPLATE_OVERHEAD_TOKENS,
) -> int:
    """Cost of a complete chat envelope under ``counter``.

    An exact counter renders the pinned chat template itself, so no
    approximation is added to its result.  Only the approximate path pays the
    template overhead estimate.
    """
    count_messages = getattr(counter, "count_messages", None)
    if callable(count_messages):
        # The serving tokenizer renders role markers and generation prompt from
        # its pinned Jinja template. Never add a JSON/UTF-8 approximation to
        # this exact count.
        return count_messages(messages)
    rendered = json.dumps(
        [{"role": role, "content": content} for role, content in messages],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return counter.count(rendered) + template_overhead_tokens


def input_token_capacity(
    *,
    serving_context_tokens: int = SERVING_CONTEXT_TOKENS,
    max_answer_tokens: int = MAX_ANSWER_TOKENS,
    template_overhead_tokens: int = TEMPLATE_OVERHEAD_TOKENS,
    image_reserve_tokens: int = 0,
) -> int:
    """Tokens left for prompt input after every reserve is withheld."""
    capacity = (
        serving_context_tokens
        - max_answer_tokens
        - template_overhead_tokens
        - image_reserve_tokens
    )
    return max(0, capacity)


def assert_prompt_fits_serving_window(
    messages: Sequence[tuple[str, str]],
    *,
    counter: TokenCounter = CONSERVATIVE_TOKEN_COUNTER,
    serving_context_tokens: int = SERVING_CONTEXT_TOKENS,
    max_answer_tokens: int = MAX_ANSWER_TOKENS,
    template_overhead_tokens: int = TEMPLATE_OVERHEAD_TOKENS,
    image_reserve_tokens: int = 0,
) -> int:
    """Reject a prompt that cannot fit the window, before any dispatch.

    Returns the measured envelope cost so callers can record it.  Raises
    ``PromptBudgetExceeded`` otherwise; no model request must be issued after
    this raises.
    """
    tokens = prompt_envelope_tokens(messages, counter, template_overhead_tokens)
    if tokens + max_answer_tokens + image_reserve_tokens > serving_context_tokens:
        raise PromptBudgetExceeded("prompt exceeds the serving context window")
    return tokens


def is_exact_token_counter(counter: TokenCounter) -> bool:
    """Whether ``counter`` renders the serving chat template (an exact count)."""

    return callable(getattr(counter, "count_messages", None))


@dataclass(frozen=True, slots=True)
class PromptWindowCheck:
    """The one final window check of a prompt that is never trimmed.

    ``tokens`` is the envelope count under the counter used; ``exact`` says
    whether that counter is the serving tokenizer; ``fits`` whether prompt,
    answer and image reserve fit the window under that count.  A result with
    ``fits`` false is only ever returned for a non-exact (byte) count.
    """

    tokens: int
    exact: bool
    fits: bool


def check_prompt_fits_serving_window(
    messages: Sequence[tuple[str, str]],
    *,
    counter: TokenCounter,
    serving_context_tokens: int = SERVING_CONTEXT_TOKENS,
    max_answer_tokens: int = MAX_ANSWER_TOKENS,
    template_overhead_tokens: int = TEMPLATE_OVERHEAD_TOKENS,
    image_reserve_tokens: int = 0,
) -> PromptWindowCheck:
    """Reject only a prompt the exact counter proves too long; never trim.

    With the exact MedMo counter this raises ``PromptBudgetExceeded`` exactly
    like ``assert_prompt_fits_serving_window``; so does any counter when the
    answer and image reserves alone already fill the window.  With the conservative byte
    bound it never raises: that bound over-counts real tokens several-fold, so
    it would refuse prompts the model accepts.  The caller records a result
    whose ``fits`` is false; the model server remains the authority.
    """

    if max_answer_tokens + image_reserve_tokens >= serving_context_tokens:
        # Certain under any counter: the reserves alone fill the window.
        raise PromptBudgetExceeded("prompt reserves exceed the serving context window")
    exact = is_exact_token_counter(counter)
    tokens = prompt_envelope_tokens(messages, counter, template_overhead_tokens)
    fits = tokens + max_answer_tokens + image_reserve_tokens <= serving_context_tokens
    if exact and not fits:
        raise PromptBudgetExceeded("prompt exceeds the serving context window")
    return PromptWindowCheck(tokens=tokens, exact=exact, fits=fits)
