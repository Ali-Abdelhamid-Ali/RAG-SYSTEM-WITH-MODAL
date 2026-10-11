"""Workload synthesis and scenario configuration for the RAG load tests.

NOT EXECUTED -- requires an approved paid allocation.

Pure: no Locust import, no network.  Builds request bodies sized from the
evidence this repository holds, reads scenario parameters from the
environment, and classifies gateway responses.  Where a workload figure is a
user decision (think time, user counts, burst shape) it is a required
parameter with no default; where it is unknown it is labelled so.

Evidence used for request shapes
--------------------------------
* Questions: the 30 curated evaluation prompts in
  ``test/evaluation/ophthalmology_questions.v1.json`` (25..109 UTF-8 bytes).
  Real question text, but curated evaluation questions -- not a student
  question log, which does not exist in this tree.
* Retrieved context: chunks of 600..2,058 bytes, kept up to 5 sources inside an
  8,000-byte context budget (``docs/implementation/retrieval-quality-offline-20261005.md``
  sections 3-4; ``rerank_top_k_out`` 5 at ``scr/gpu_modal/query_path_inference/config.py:207``).
  That chunk range comes from an 8-chunk development corpus, not production.
* Rerank window: 50 candidates (``rerank_top_k_in``, ``config.py:206``).
* Answer: ``max_tokens`` 512 (``scr/prompt_budget.py:120``), streamed.
* Ingestion: 16 texts per embedding call, the batch ceiling
  (``scr/stores/library/chunk_provenance.py:29``).
* History: up to 20 prior messages and 24,000 characters
  (``RAVEN_CHAT_HISTORY_LIMIT`` / ``_CHAR_BUDGET`` code defaults,
  ``scr/integrations/raven_chat_service.py:430-431``); how much history real turns carry is
  UNKNOWN, so it is a parameter that defaults to none.

Token counts are not computable here without the serving tokenizer.  Bytes are
an upper bound on tokens (``scr/prompt_budget.py:189-206``), so the "ceiling"
profile's 7,552-byte prompt is at most 7,552 tokens; the true count, and the
real prompt token distribution, come back in each response's ``usage`` and are
recorded by the scripts.
"""

from __future__ import annotations

import json
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_QUESTION_FILE = REPO_ROOT / "test" / "evaluation" / "ophthalmology_questions.v1.json"

# Gateway contract (scr/gpu_modal/gateway/app.py:74-76,84-85; config.py:89-92).
CHAT_MODEL = "medmo-8b-fp8"
EMBEDDING_MODEL = "bge-m3"
RERANKER_MODEL = "bge-reranker-v2-m3"
HYBRID_EMBEDDING_MODEL = "bge-m3-hybrid-v1"
PRIORITY_HEADER = "X-RAG-Priority"
DISPATCH_STATE_HEADER = "X-RAG-Dispatch-State"
FALLBACK_HEADER = "X-RAG-Fallback"
CHAT_PATH = "/v1/chat/completions"
EMBEDDINGS_PATH = "/v1/embeddings"
HYBRID_EMBEDDINGS_PATH = "/v1/hybrid/embeddings"
RERANK_PATH = "/v1/rerank"

# Evidence-derived envelope (see module docstring).
MAX_ANSWER_TOKENS = 512
PROMPT_CEILING_TOKENS = 7_552
CONTEXT_BYTE_BUDGET = 8_000
CHUNK_BYTES_MIN = 600
CHUNK_BYTES_MAX = 2_058
RERANK_KEEP = 5
RERANK_WINDOW = 50
INGESTION_BATCH_TEXTS = 16
HISTORY_MESSAGE_LIMIT = 20
HISTORY_CHAR_BUDGET = 24_000

SYSTEM_PROMPT = (
    "You are a study assistant for medical students. Answer only from the provided sources, "
    "cite them, and say so when the sources do not contain the answer."
)

# Neutral filler vocabulary for synthetic context.  ASCII, so bytes == chars.
_FILLER_WORDS = (
    "retina", "optic", "nerve", "pressure", "lens", "cornea", "drainage", "angle", "field",
    "vision", "screening", "treatment", "examination", "pupil", "fluid", "chamber", "risk",
    "factor", "symptom", "diagnosis", "eye", "drops", "surgery", "laser", "glasses", "focus",
)

SCENARIOS = ("steady", "spike", "ingestion_burst", "gpu_kill")
PROFILES = ("evidence", "ceiling")


# --------------------------------------------------------------------------
# Questions and synthetic text
# --------------------------------------------------------------------------

def load_question_pool(path: Path | str = DEFAULT_QUESTION_FILE) -> tuple[str, ...]:
    """Return the prompt strings of the evaluation fixture; refuse an empty pool."""

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    questions = data.get("questions") if isinstance(data, dict) else None
    if not isinstance(questions, list):
        raise ValueError("question file has no 'questions' list")
    pool = tuple(
        item["prompt"].strip()
        for item in questions
        if isinstance(item, dict) and isinstance(item.get("prompt"), str) and item["prompt"].strip()
    )
    if not pool:
        raise ValueError("question file holds no usable prompt")
    return pool


def filler_text(rng: random.Random, size_bytes: int) -> str:
    """Deterministic ASCII text of exactly ``size_bytes`` bytes."""

    if size_bytes <= 0:
        return ""
    words: list[str] = []
    length = 0
    while length < size_bytes:
        word = rng.choice(_FILLER_WORDS)
        words.append(word)
        length += len(word) + 1
    return " ".join(words)[:size_bytes]


def sample_chunk(rng: random.Random) -> str:
    return filler_text(rng, rng.randint(CHUNK_BYTES_MIN, CHUNK_BYTES_MAX))


def assemble_sources(rng: random.Random) -> tuple[str, ...]:
    """Keep up to ``RERANK_KEEP`` chunks while they fit the context byte budget.

    Mirrors the source-assembly mechanism (keep 5, then the byte budget binds),
    not a fitted distribution; on the development corpus the same mechanism
    averaged 4.35 sources.
    """

    sources: list[str] = []
    used = 0
    for _ in range(RERANK_KEEP):
        chunk = sample_chunk(rng)
        if used + len(chunk.encode("utf-8")) > CONTEXT_BYTE_BUDGET:
            break
        sources.append(chunk)
        used += len(chunk.encode("utf-8"))
    return tuple(sources)


def history_messages(rng: random.Random, count: int) -> list[dict[str, str]]:
    """``count`` alternating prior messages within the character budget."""

    if not 0 <= count <= HISTORY_MESSAGE_LIMIT:
        raise ValueError(f"history message count must be 0..{HISTORY_MESSAGE_LIMIT}")
    if count == 0:
        return []
    per_message = HISTORY_CHAR_BUDGET // count
    return [
        {"role": "user" if index % 2 == 0 else "assistant", "content": filler_text(rng, rng.randint(1, per_message))}
        for index in range(count)
    ]


def build_chat_body(
    rng: random.Random,
    question: str,
    *,
    profile: str,
    history_count: int = 0,
) -> dict[str, object]:
    """An OpenAI-compatible streamed chat request in the shape the app sends."""

    if profile not in PROFILES:
        raise ValueError(f"profile must be one of {PROFILES}")
    if profile == "ceiling":
        # Bytes >= tokens, so this prompt is at most PROMPT_CEILING_TOKENS
        # tokens and always fits the 8,192-token window with 512 to generate.
        overhead = len(SYSTEM_PROMPT.encode("utf-8")) + len(question.encode("utf-8")) + 64
        context = filler_text(rng, max(0, PROMPT_CEILING_TOKENS - overhead))
        sources: tuple[str, ...] = (context,)
        history: list[dict[str, str]] = []
    else:
        sources = assemble_sources(rng)
        history = history_messages(rng, history_count)
    context_block = "\n\n".join(f"[Source {index + 1}]\n{text}" for index, text in enumerate(sources))
    messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(history)
    messages.append({"role": "user", "content": f"Sources:\n{context_block}\n\nQuestion: {question}"})
    return {
        "model": CHAT_MODEL,
        "messages": messages,
        "stream": True,
        "max_tokens": MAX_ANSWER_TOKENS,
        # Asks the server for the final usage counts, which carry the real
        # prompt token count.  Passed through by the gateway and the query
        # wrapper; SGLang 0.5.19's support for it is to be verified on the
        # first approved run (a missing usage shows up as unmetered).
        "stream_options": {"include_usage": True},
    }


def build_search_embedding_body(question: str) -> dict[str, object]:
    return {"model": EMBEDDING_MODEL, "input": [question]}


def build_rerank_body(rng: random.Random, question: str) -> dict[str, object]:
    return {
        "model": RERANKER_MODEL,
        "query": question,
        "documents": [sample_chunk(rng) for _ in range(RERANK_WINDOW)],
    }


def build_ingestion_body(rng: random.Random, *, hybrid: bool) -> dict[str, object]:
    return {
        "model": HYBRID_EMBEDDING_MODEL if hybrid else EMBEDDING_MODEL,
        "input": [sample_chunk(rng) for _ in range(INGESTION_BATCH_TEXTS)],
    }


# --------------------------------------------------------------------------
# Think time
# --------------------------------------------------------------------------

def think_time_sampler(mean_seconds: float, rng: random.Random):
    """Exponential think time with the operator-supplied mean.

    The mean is ``<DECISION REQUIRED: think time>``
    (claude-code-system-design-prompt.md section 1); the brief's 120 s is an
    illustration and is NOT a default here.  Exponential gaps make each
    student's questions a Poisson stream, the standard closed-loop model --
    the shape is a modelling choice, stated as one.
    """

    if not math.isfinite(mean_seconds) or mean_seconds <= 0:
        raise ValueError("think time mean must be positive")

    def sample() -> float:
        return rng.expovariate(1.0 / mean_seconds)

    return sample


# --------------------------------------------------------------------------
# Scenario configuration (environment only; decisions have no defaults)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Stage:
    """Hold ``users`` from ``start`` (seconds since test start), ramping at ``spawn_rate``."""

    start: float
    users: int
    spawn_rate: float
    label: str


@dataclass(frozen=True)
class ScenarioConfig:
    name: str
    think_time_mean_seconds: float
    profile: str
    history_count: int
    stages: tuple[Stage, ...]
    ingestion_users: int = 0
    ingestion_window: tuple[float, float] | None = None
    ingestion_priority: str | None = None
    ingestion_hybrid: bool = False
    operator_events: tuple[tuple[float, str], ...] = ()

    @property
    def peak_users(self) -> int:
        return max(stage.users for stage in self.stages)

    def stage_at(self, elapsed: float) -> Stage:
        current = self.stages[0]
        for stage in self.stages:
            if elapsed >= stage.start:
                current = stage
        return current

    def phase_at(self, elapsed: float) -> str:
        return self.stage_at(elapsed).label

    def describe(self) -> tuple[str, ...]:
        lines = [
            f"Scenario: {self.name}; profile {self.profile}; history messages {self.history_count}",
            f"Think time: exponential, mean {self.think_time_mean_seconds} s (operator-supplied decision)",
        ]
        lines.extend(
            f"  from {stage.start:.0f} s: {stage.users} users at {stage.spawn_rate}/s [{stage.label}]"
            for stage in self.stages
        )
        if self.ingestion_users:
            start, end = self.ingestion_window or (0.0, 0.0)
            lines.append(
                f"  ingestion: {self.ingestion_users} users active {start:.0f}-{end:.0f} s,"
                f" priority header {self.ingestion_priority!r}, route {'hybrid' if self.ingestion_hybrid else 'dense'}"
            )
        lines.extend(f"  OPERATOR at {at:.0f} s: {text}" for at, text in self.operator_events)
        lines.append(
            f"Expected paid model calls per chat question: 3 (search embedding, rerank of {RERANK_WINDOW}, "
            f"streamed answer of <= {MAX_ANSWER_TOKENS} tokens)"
        )
        return tuple(lines)


class ScenarioError(ValueError):
    pass


def _required_int(environ: Mapping[str, str], name: str, *, minimum: int = 1) -> int:
    raw = environ.get(name, "").strip()
    if not raw:
        raise ScenarioError(f"{name} is required (a decision, so it has no default)")
    try:
        value = int(raw)
    except ValueError:
        raise ScenarioError(f"{name} must be a whole number") from None
    if value < minimum:
        raise ScenarioError(f"{name} must be at least {minimum}")
    return value


def _required_float(environ: Mapping[str, str], name: str) -> float:
    raw = environ.get(name, "").strip()
    if not raw:
        raise ScenarioError(f"{name} is required (a decision, so it has no default)")
    try:
        value = float(raw)
    except ValueError:
        raise ScenarioError(f"{name} must be a number") from None
    if not math.isfinite(value) or value <= 0:
        raise ScenarioError(f"{name} must be positive")
    return value


def scenario_from_environment(name: str, environ: Mapping[str, str]) -> ScenarioConfig:
    """Build one scenario.  Raises ``ScenarioError`` naming every missing decision."""

    if name not in SCENARIOS:
        raise ScenarioError(f"unknown scenario {name!r}")
    errors: list[str] = []

    def take(function, *args, **kwargs):
        try:
            return function(environ, *args, **kwargs)
        except ScenarioError as error:
            errors.append(str(error))
            return None

    think = take(_required_float, "RAG_LOADTEST_THINK_TIME_SECONDS")
    profile = environ.get("RAG_LOADTEST_PROFILE", "evidence").strip()
    if profile not in PROFILES:
        errors.append(f"RAG_LOADTEST_PROFILE must be one of {PROFILES}")
    history_raw = environ.get("RAG_LOADTEST_HISTORY_MESSAGES", "0").strip() or "0"
    try:
        history = int(history_raw)
        if not 0 <= history <= HISTORY_MESSAGE_LIMIT:
            raise ValueError
    except ValueError:
        errors.append(f"RAG_LOADTEST_HISTORY_MESSAGES must be 0..{HISTORY_MESSAGE_LIMIT}")
        history = 0

    stages: tuple[Stage, ...] = ()
    extra: dict[str, object] = {}
    if name in {"steady", "gpu_kill", "ingestion_burst"}:
        users = take(_required_int, "RAG_LOADTEST_USERS")
        rate = take(_required_float, "RAG_LOADTEST_SPAWN_RATE")
        if users is not None and rate is not None:
            stages = (Stage(0.0, users, rate, "baseline"),)
    if name == "spike":
        base = take(_required_int, "RAG_LOADTEST_BASE_USERS")
        rate = take(_required_float, "RAG_LOADTEST_SPAWN_RATE")
        spike = take(_required_int, "RAG_LOADTEST_SPIKE_USERS")
        at = take(_required_float, "RAG_LOADTEST_SPIKE_AT_SECONDS")
        window = take(_required_float, "RAG_LOADTEST_SPIKE_WINDOW_SECONDS")
        hold = take(_required_float, "RAG_LOADTEST_SPIKE_HOLD_SECONDS")
        if None not in (base, rate, spike, at, window, hold):
            if spike <= base:
                errors.append("RAG_LOADTEST_SPIKE_USERS must exceed RAG_LOADTEST_BASE_USERS")
            else:
                stages = (
                    Stage(0.0, base, rate, "baseline"),
                    # The burst window is the time the extra users take to
                    # arrive: <DECISION REQUIRED: burst window>.
                    Stage(at, spike, (spike - base) / window, "spike"),
                    Stage(at + window + hold, base, (spike - base) / window, "after"),
                )
    if name == "ingestion_burst":
        ingest_users = take(_required_int, "RAG_LOADTEST_INGESTION_USERS")
        start = take(_required_float, "RAG_LOADTEST_INGESTION_AT_SECONDS")
        duration = take(_required_float, "RAG_LOADTEST_INGESTION_DURATION_SECONDS")
        priority = environ.get("RAG_LOADTEST_INGESTION_PRIORITY", "").strip()
        if priority not in {"batch", "absent"}:
            errors.append(
                "RAG_LOADTEST_INGESTION_PRIORITY must be 'batch' (the gateway mechanism) or 'absent' "
                "(what the library worker sends today -- no header, so interactive)"
            )
        hybrid_raw = environ.get("RAG_LOADTEST_INGESTION_HYBRID", "false").strip().lower()
        if hybrid_raw not in {"true", "false"}:
            errors.append("RAG_LOADTEST_INGESTION_HYBRID must be true or false")
        if None not in (ingest_users, start, duration) and stages:
            chat_users = stages[0].users
            rate = stages[0].spawn_rate
            stages = (
                Stage(0.0, chat_users + ingest_users, rate, "baseline"),
                Stage(start, chat_users + ingest_users, rate, "burst"),
                Stage(start + duration, chat_users + ingest_users, rate, "after"),
            )
            extra = {
                "ingestion_users": ingest_users,
                "ingestion_window": (start, start + duration),
                "ingestion_priority": priority,
                "ingestion_hybrid": hybrid_raw == "true",
            }
    if name == "gpu_kill":
        kill_at = take(_required_float, "RAG_LOADTEST_KILL_AT_SECONDS")
        restore_at = take(_required_float, "RAG_LOADTEST_RESTORE_AT_SECONDS")
        if None not in (kill_at, restore_at) and stages:
            if restore_at <= kill_at:
                errors.append("RAG_LOADTEST_RESTORE_AT_SECONDS must be after RAG_LOADTEST_KILL_AT_SECONDS")
            else:
                base = stages[0]
                stages = (
                    base,
                    Stage(kill_at, base.users, base.spawn_rate, "killed"),
                    Stage(restore_at, base.users, base.spawn_rate, "restored"),
                )
                extra = {
                    "operator_events": (
                        (kill_at, "stop the GPU upstream now (this script never does it)"),
                        (restore_at, "restore the GPU upstream now (a restore is a cold start: paid)"),
                    )
                }
    if errors:
        raise ScenarioError("; ".join(errors))
    return ScenarioConfig(
        name=name,
        think_time_mean_seconds=think,
        profile=profile,
        history_count=history,
        stages=stages,
        **extra,
    )


# --------------------------------------------------------------------------
# Response classification (the gateway's refusal contract)
# --------------------------------------------------------------------------

def classify_response(status: int, headers: Mapping[str, str]) -> str:
    """One closed label per response, from the gateway's documented contract.

    * ``refused_not_dispatched`` -- 429/503 the gateway proved it never sent
      upstream (``X-RAG-Dispatch-State: not-dispatched``, app.py:106-118);
      safe to requeue, the graceful-degradation outcome.
    * ``upstream_error`` -- any other 5xx: ambiguous, may have begun work.
    * ``client_error`` -- 4xx other than 429.
    """

    lowered = {key.lower(): value for key, value in headers.items()}
    if 200 <= status < 300:
        return "ok"
    if status in {429, 503} and lowered.get(DISPATCH_STATE_HEADER.lower()) == "not-dispatched":
        return "refused_not_dispatched"
    if status >= 500:
        return "upstream_error"
    return "client_error"


def has_content(event: Mapping[str, object]) -> bool:
    """Same definition as the gateway's meter (scr/gpu_modal/gateway/telemetry.py:151-167)."""

    choices = event.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict):
            for key in ("content", "reasoning_content"):
                value = delta.get(key)
                if isinstance(value, str) and value:
                    return True
        text = choice.get("text")
        if isinstance(text, str) and text:
            return True
    return False


def parse_sse_data_line(line: bytes | str) -> dict | None:
    """Return the JSON object of one ``data:`` line, or ``None``."""

    text = line.decode("utf-8", "replace") if isinstance(line, bytes) else line
    if not text.startswith("data:"):
        return None
    payload = text[5:].strip()
    if not payload or payload == "[DONE]":
        return None
    try:
        parsed = json.loads(payload)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def slo_verdict(observed: float | None, target_env: str, environ: Mapping[str, str]) -> str:
    """Pass/fail only against a target the user chose; otherwise say so."""

    raw = environ.get(target_env, "").strip()
    if not raw:
        return f"no verdict: {target_env} unset -- <DECISION REQUIRED>"
    try:
        target = float(raw)
    except ValueError:
        return f"no verdict: {target_env} is not a number"
    if observed is None:
        return "no verdict: nothing observed"
    return "PASS" if observed <= target else "FAIL"


def percentile(values: Sequence[float], q: float) -> float | None:
    """Nearest-rank percentile; ``None`` for an empty sample."""

    if not values:
        return None
    if not 0 < q <= 100:
        raise ValueError("q must be in (0, 100]")
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]
