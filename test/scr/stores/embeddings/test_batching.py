"""The one declared embedding batch ceiling, and the four bounds it enforces.

Nothing here dispatches.  Every test drives the planner, the provider classes'
published batch contracts, or a plain callable, so an autouse fixture can
forbid ``httpx.Client.send`` outright -- this file deliberately contains no
``MockTransport`` client, because a blanket send-fail fixture would break one.

No paid call is possible from this file: no gateway URL is configured,
``httpx`` ``send`` is forbidden, and the only dispatch is a local function.
(No ledger envelope is provided either, but since M4.12 an unconfigured ledger
no longer refuses, so that is not what keeps this file free.)
"""

from __future__ import annotations

import ast
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path

import httpx
import pytest

from scr.helper import MAX_EMBEDDING_BATCH_SIZE
from scr.prompt_budget import CONSERVATIVE_TOKEN_COUNTER
from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES
from scr.stores.embeddings.batching import (
    DEFAULT_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
    EMBEDDING_RETRY_MAX_DEPTH,
    HYBRID_SERVICE_MAX_INPUTS,
    HYBRID_SERVICE_MAX_REQUEST_BYTES,
    HYBRID_SERVICE_MAX_TEXT_CHARACTERS,
    MAX_EMBEDDING_BATCH_TEXTS,
    MAX_EMBEDDING_BATCH_TOKENS,
    MAX_EMBEDDING_REQUEST_BYTES,
    MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS,
    MAX_EMBEDDING_TOKENS_PER_TEXT,
    MIN_EMBEDDING_TOKENS_PER_SECOND,
    EmbeddingBatchCeilings,
    EmbeddingBatchInvalid,
    EmbeddingItem,
    EmbeddingResultMismatch,
    dense_gateway_ceilings,
    embed_batched,
    hybrid_gateway_ceilings,
    local_encoder_ceilings,
    ordered_results,
    plan_embedding_batches,
)
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import (
    BGEProviderResponseError,
    BGEProviderUnavailable,
    ModalBGEEmbeddingProvider,
)
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import (
    HybridEmbeddingUnavailable,
    ModalBGEHybridEmbeddingProvider,
)
# The semantic-chunking policy is the last consumer that used to restate the
# ceiling. Imported here so the AST proof below is backed by the real default.
from scr.stores.documents.semantic_chunker import SemanticChunkPolicy


REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
SOURCE_ROOT = REPOSITORY_ROOT / "scr"
BATCHING_MODULE = SOURCE_ROOT / "stores" / "embeddings" / "batching.py"

ARABIC = "الالتهاب الرئوي الحاد يصيب الحويصلات الهوائية ويسبب الحمى والسعال. "
ENGLISH = "Acute pneumonia inflames the alveoli and presents with fever and cough. "


@pytest.fixture(autouse=True)
def _forbid_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test in this file may open a socket or reach the paid gateway."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("HTTP must not run in the embedding batching tests")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


def _items(texts) -> list[EmbeddingItem]:
    return [EmbeddingItem(f"c{index}", text) for index, text in enumerate(texts)]


def _body_bytes(texts) -> int:
    return len(
        json.dumps({"model": "bge-m3", "input": list(texts)}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )


# ---------------------------------------------------------------------------
# (1) Exactly one declared ceiling; no provider carries a batch number
# ---------------------------------------------------------------------------


# The modules that plan or issue an embedding batch.  ``scr/gpu_modal`` is
# excluded because it is deployed separately: its constants are the serving-side
# facts ``batching`` mirrors, and the drift test below compares them instead of
# letting them be re-declared.
_EMBEDDING_BATCH_SURFACE = (
    SOURCE_ROOT / "stores" / "embeddings",
    SOURCE_ROOT / "stores" / "library" / "pipeline.py",
    SOURCE_ROOT / "stores" / "library" / "semantic_ingestion.py",
    # Added after it was found to carry a sixth copy. ``chunk_provenance``
    # validates the policy a retained manifest records, so it bounds the same
    # batch width from the reading side -- and it pinned the LangChain policy
    # at 8 while the producer moved to the declared ceiling, which made the
    # pipeline reject a manifest it had just written. A validator is part of
    # this surface precisely because it can refuse the widened batch.
    SOURCE_ROOT / "stores" / "library" / "chunk_provenance.py",
    SOURCE_ROOT / "stores" / "documents" / "semantic_chunker.py",
    # ``controllers/datacontroller.py`` was on this surface until the legacy
    # RAG controller path was retired on 2026-10-06.
)

# Nothing is handed back any more.  ``semantic_ingestion`` and
# ``semantic_chunker`` were the last two modules on this surface that restated
# their own batch numbers (``batch_size=8``, ``embedding_max_tokens=8192``, and
# a hard cap written as ``not 1 <= self.batch_size <= 8``); they now derive
# both from ``hybrid_gateway_ceilings()``.  The mapping stays, empty, because
# the AST test below reads it: a future scope exclusion has somewhere declared
# to go instead of being written as a silent ``continue``.
_HANDED_BACK: dict[str, set[tuple[str, int]]] = {}

_BATCH_PARAMETER_NAMES = frozenset(
    {
        "batch_size",
        "max_items",
        "max_texts",
        "max_inputs",
        "max_batch_size",
        "max_body_bytes",
        "max_request_bytes",
        "max_batch_tokens",
        "max_tokens_per_text",
        "embedding_max_tokens",
    }
)


def _surface_sources() -> list[Path]:
    paths: list[Path] = []
    for entry in _EMBEDDING_BATCH_SURFACE:
        candidates = sorted(entry.rglob("*.py")) if entry.is_dir() else [entry]
        paths.extend(path for path in candidates if "__pycache__" not in path.parts)
    return paths


def _declared_batch_numbers(path: Path) -> set[tuple[str, int]]:
    """Every integer literal bound to a batch parameter or compared to a count."""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[tuple[str, int]] = set()
    for node in ast.walk(tree):
        # ``batch_size=12``, ``max_items=8``.
        if isinstance(node, ast.keyword) and node.arg in _BATCH_PARAMETER_NAMES:
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, int):
                found.add((node.arg, node.value.value))
        # ``batch_size: int = 8`` and ``max_items: int = 64`` in a dataclass or
        # a signature default.
        if isinstance(node, (ast.AnnAssign,)) and isinstance(node.target, ast.Name):
            if node.target.id in _BATCH_PARAMETER_NAMES and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, int):
                    found.add((node.target.id, node.value.value))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = node.args
            pairs = list(zip([argument.arg for argument in arguments.kwonlyargs], arguments.kw_defaults))
            positional = arguments.posonlyargs + arguments.args
            pairs += list(
                zip([argument.arg for argument in positional[len(positional) - len(arguments.defaults):]], arguments.defaults)
            )
            for name, default in pairs:
                if name in _BATCH_PARAMETER_NAMES and isinstance(default, ast.Constant) and isinstance(default.value, int):
                    found.add((name, default.value))
        # ``if not 1 <= self.batch_size <= 8`` -- a ceiling written as a bound.
        #
        # ``policy["batch_size"]`` counts too. Reading only ``.attr`` and
        # ``.id`` was the blind spot that let ``chunk_provenance`` keep a
        # hardcoded 8 through the task that was meant to remove every copy: a
        # subscript into a dict is the same declaration written differently.
        if isinstance(node, ast.Compare):
            attribute_names = set()
            for target in [node.left, *node.comparators]:
                if isinstance(target, ast.Attribute):
                    attribute_names.add(target.attr)
                elif isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant):
                    attribute_names.add(target.slice.value)
                else:
                    attribute_names.add(getattr(target, "id", None))
            touched = attribute_names & _BATCH_PARAMETER_NAMES
            if touched:
                for comparator in [node.left, *node.comparators]:
                    if isinstance(comparator, ast.Constant) and isinstance(comparator.value, int) and comparator.value > 1:
                        found.add((sorted(touched)[0], comparator.value))
    return found


def test_no_module_but_the_declared_ceiling_hardcodes_a_batch_number() -> None:
    """(1) One declared ceiling, and an AST proof that nothing re-declares it.

    The defect was never a missing limit: it was *five* limits.  ``scr/helper``
    published 64, ``BGEM3ModalProvider`` hardcoded ``min(len(texts), 12)``,
    ``pipeline.pack_hybrid_embedding_batches`` hardcoded 8 against a service
    that accepts 16, and the semantic-chunking pair still declares 8 twice.  A
    behavioural test would have passed on every one of them, because each
    produced correct vectors -- just too few per paid call.  This parses the
    sources instead, so a sixth copy fails at once.
    """

    offenders: list[str] = []
    for path in _surface_sources():
        if path == BATCHING_MODULE:
            continue
        relative = str(path.relative_to(REPOSITORY_ROOT))
        declared = _declared_batch_numbers(path)
        allowed = _HANDED_BACK.get(relative, set())
        offenders.extend(
            f"{relative}: {name}={value}" for name, value in sorted(declared - allowed)
        )
    assert offenders == [], (
        "An embedding batch limit must be declared only in "
        "scr/stores/embeddings/batching.py; found "
        f"{offenders}"
    )


def test_the_semantic_chunking_pair_declares_no_batch_number_and_derives_the_width() -> None:
    """The last two hand-backs are taken: the semantic pair derives its width.

    ``semantic_ingestion`` built the policy with ``batch_size=8`` and
    ``semantic_chunker`` both defaulted *and hard-capped* it at 8, against a
    hybrid ceiling of 16 inputs per request.  That halved
    the width of every semantic-profile embedding call, so the profile issued
    twice the gateway calls -- and twice the ledger units -- one request would
    have covered.  The cap had to go first, because it would have refused the
    wider value the other file now passes.

    Asserted by parsing both sources, not by behaviour: a behavioural test
    passes on a too-small batch, because a too-small batch still returns
    correct vectors.  Only the source says whether a number was re-declared.
    """

    assert _HANDED_BACK == {}, "nothing is excluded from this surface any more"
    for relative in (
        "scr/stores/library/semantic_ingestion.py",
        "scr/stores/documents/semantic_chunker.py",
    ):
        assert _declared_batch_numbers(REPOSITORY_ROOT / relative) == set(), relative

    # ...and the value they now derive is the deployed service's own ceiling,
    # which is twice what both files used to hardcode.
    assert HYBRID_SERVICE_MAX_INPUTS == 16
    assert hybrid_gateway_ceilings().max_texts == 16
    assert SemanticChunkPolicy().batch_size == hybrid_gateway_ceilings().max_texts
    assert SemanticChunkPolicy().embedding_max_tokens == MAX_EMBEDDING_TOKENS_PER_TEXT
    # The hard cap is gone: the wider width the ingestion graph passes is
    # accepted rather than refused.
    assert replace(SemanticChunkPolicy(), batch_size=16).batch_size == 16
    with pytest.raises(ValueError):
        replace(SemanticChunkPolicy(), batch_size=17)


def test_every_provider_and_pipeline_derives_its_width_from_the_one_ceiling() -> None:
    """The declared ceiling is the value every route actually uses."""

    assert MAX_EMBEDDING_BATCH_TEXTS is MAX_EMBEDDING_BATCH_SIZE
    assert MAX_EMBEDDING_REQUEST_BYTES == MAX_SIGNED_BODY_BYTES

    assert dense_gateway_ceilings().max_texts == MAX_EMBEDDING_BATCH_TEXTS
    assert local_encoder_ceilings().max_texts == MAX_EMBEDDING_BATCH_TEXTS
    # The hybrid service enforces a lower count, so the lower one wins.
    assert hybrid_gateway_ceilings().max_texts == min(MAX_EMBEDDING_BATCH_TEXTS, HYBRID_SERVICE_MAX_INPUTS)

    from scr.stores.embeddings.providers import ModalBGEHybridEmbeddingProvider as hybrid_module

    assert hybrid_module.MAX_HYBRID_INPUTS == hybrid_gateway_ceilings().max_texts
    assert hybrid_module.MAX_HYBRID_REQUEST_BYTES == hybrid_gateway_ceilings().max_request_bytes
    assert hybrid_module.MAX_HYBRID_TIMEOUT_SECONDS == MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS

    # The dense worker route now packs sixteen-wide hybrid batches, not eight.
    assert len(ModalBGEHybridEmbeddingProvider.plan_batches([f"t{index}" for index in range(20)])[0]) == 16


def _mirrored_constants(path: Path) -> dict[str, int]:
    """Read a separately deployed module's integer constants without importing it."""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Constant, ast.BinOp)):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    try:
                        found[target.id] = int(eval(compile(ast.Expression(node.value), "<const>", "eval"), {}, {}))
                    except Exception:
                        continue
    return found


def _settings_field_defaults(path: Path, class_name: str) -> dict[str, int]:
    """Read a pydantic settings class's integer ``Field(default, ...)`` values without importing it."""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: dict[str, int] = {}
    for node in tree.body:
        if not (isinstance(node, ast.ClassDef) and node.name == class_name):
            continue
        for item in node.body:
            if not (isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)):
                continue
            value = item.value
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "Field"
                and value.args
                and isinstance(value.args[0], ast.Constant)
                and isinstance(value.args[0].value, int)
                and not isinstance(value.args[0].value, bool)
            ):
                found[item.target.id] = value.args[0].value
    return found


def test_the_hybrid_route_ceilings_fit_inside_the_live_query_service() -> None:
    """The client may only send what the one deployed service accepts.

    ``/v1/embeddings`` and ``/v1/hybrid/embeddings`` are served by
    ``rag-query-path-inference`` (``scr/gpu_modal/query_path_inference``).  It
    is deployed separately and must not be imported into the API image, so its
    limits are read here by parsing the real sources.  Drift that would let the
    client build a batch the service refuses fails this test instead of
    producing gateway 400s the first time a wide batch is sent under load.
    """

    serving_root = SOURCE_ROOT / "gpu_modal" / "query_path_inference"
    settings = _settings_field_defaults(serving_root / "config.py", "QueryPathSettings")
    served = _mirrored_constants(serving_root / "http_server.py")

    # Both embedding routes refuse more than ``max_inputs`` texts per request.
    assert HYBRID_SERVICE_MAX_INPUTS <= settings["max_inputs"]
    assert hybrid_gateway_ceilings().max_texts <= settings["max_inputs"]
    # Both routes read the body through ``MAX_MODEL_REQUEST_BYTES``.
    assert HYBRID_SERVICE_MAX_REQUEST_BYTES == served["MAX_MODEL_REQUEST_BYTES"]
    assert hybrid_gateway_ceilings().max_request_bytes <= served["MAX_MODEL_REQUEST_BYTES"]
    # The service rejects (never truncates) a query above ``embedding_max_length``.
    assert settings["embedding_max_length"] == MAX_EMBEDDING_TOKENS_PER_TEXT
    # ``HYBRID_SERVICE_MAX_TEXT_CHARACTERS`` has no serving counterpart: the
    # live service bounds a request by bytes and tokens only, so the character
    # ceiling is a client-side bound that can only make a batch smaller.

    # The gateway's request deadline is the other value that cannot be
    # imported.
    gateway = (SOURCE_ROOT / "gpu_modal" / "gateway" / "config.py").read_text(encoding="utf-8")
    assert f'_positive_float("GATEWAY_REQUEST_TIMEOUT_SECONDS", "{MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS}")' in gateway


def test_the_retained_manifest_validator_mirrors_this_ceiling_exactly() -> None:
    """The reading side cannot be allowed to refuse what the writer produces.

    ``chunk_provenance`` validates the policy a retained library manifest
    records.  It pinned the LangChain policy's batch width at 8 while the
    chunker moved to the declared hybrid ceiling, so the pipeline rejected a
    manifest it had just written -- a defect no batching test could see,
    because it lives on the read path.

    It cannot import this module: ``scr.prompt_budget`` imports
    ``scr.stores.library.contracts``, so ``batching`` -> ``prompt_budget`` ->
    ``scr.stores.library`` closes an import cycle through that package's
    ``__init__``.  So it mirrors, and this asserts the mirror is exact -- the
    same arrangement, and the same justification, as the hybrid-service
    mirror above.
    """

    mirrored = _mirrored_constants(SOURCE_ROOT / "stores" / "library" / "chunk_provenance.py")
    assert mirrored["_MAX_LANGCHAIN_BATCH_SIZE"] == hybrid_gateway_ceilings().max_texts
    assert mirrored["_MAX_LANGCHAIN_EMBEDDING_TOKENS"] == MAX_EMBEDDING_TOKENS_PER_TEXT
    # The retired custom chunker's bound is deliberately NOT derived: it
    # describes manifests already on disk, so a later narrowing of the live
    # ceiling must not retroactively invalidate them.
    assert mirrored["_RETAINED_LEGACY_MAX_BATCH_SIZE"] == 16

    # And the validator actually admits what the chunker now writes.
    from scr.stores.library.chunk_provenance import read_chunk_semantic_metadata

    policy = asdict(SemanticChunkPolicy())
    chunking = {
        "algorithm": "langchain-experimental-semantic-v1",
        "policy": policy,
        "post_semantic_hard_cap": "exact-token-v1",
        "langchain_experimental_version": "0.4.2",
        "embedding_revision": "r",
        "tokenizer_revision": "r",
    }
    fingerprint = hashlib.sha256(json.dumps(chunking, sort_keys=True).encode()).hexdigest()
    accepted = read_chunk_semantic_metadata({
        "token_count": 10,
        "boundary_reason": "langchain_semantic",
        "chunking": chunking,
        "chunking_fingerprint": fingerprint,
    })
    assert accepted.chunking is not None
    assert accepted.chunking["policy"]["batch_size"] == hybrid_gateway_ceilings().max_texts


def test_the_unguarded_direct_modal_embedding_path_does_not_exist() -> None:
    """``BGEM3ModalProvider`` is deleted, not merely unused.

    It was a third embedding path that called Modal directly -- the access the
    hybrid provider's docstring says is "deliberately absent" -- and it carried
    no ``paid_call_guard`` at all, so it was the one embedding route in this
    repository that could spend budget without touching the fail-closed ledger.
    Nothing imported it: a repository-wide AST resolution of every first-party
    import (``collect_import_edges``) found zero inbound edges, and there is no
    factory registry, entry point, ``importlib`` lookup or ``getattr``
    indirection that could name it at runtime.  A deleted file cannot regrow a
    guard, so this asserts the absence instead of asserting the contents.
    """

    provider_directory = SOURCE_ROOT / "stores" / "embeddings" / "providers"
    assert not (provider_directory / "BGEM3ModalProvider.py").exists()
    # Every surviving provider that can reach a paid service declares the
    # ledger guard; the local encoder is the only unguarded one, by design.
    for name in ("ModalBGEEmbeddingProvider", "ModalBGEHybridEmbeddingProvider"):
        source = (provider_directory / f"{name}.py").read_text(encoding="utf-8")
        assert "paid_call_guard" in source, name
    assert "import modal" not in "\n".join(
        path.read_text(encoding="utf-8") for path in sorted(provider_directory.glob("*.py"))
    )


# ---------------------------------------------------------------------------
# (2) Bounded by tokens, and the smallest of the four ceilings wins
# ---------------------------------------------------------------------------


def test_a_batch_is_bounded_by_tokens_so_longer_chunks_make_narrower_batches() -> None:
    """(2) Token-bounded, not count-bounded.

    The same count of Arabic chunks costs several times the tokens of the same
    count of English chunks, so a count-only limit would send a request several
    times larger for Arabic.  Under a token bound the Arabic batch is narrower
    by itself, with no separate rule.
    """

    english = [f"{index} {(ENGLISH * 40)[:2800]}" for index in range(64)]
    arabic = [f"{index} {(ARABIC * 60)[:2800]}" for index in range(64)]
    ceilings = dense_gateway_ceilings()

    english_width = len(plan_embedding_batches(_items(english), ceilings=ceilings, body_bytes=_body_bytes)[0])
    arabic_width = len(plan_embedding_batches(_items(arabic), ceilings=ceilings, body_bytes=_body_bytes)[0])

    assert english_width > arabic_width
    # Neither is capped by the count ceiling: the size bounds bind first.
    assert english_width < ceilings.max_texts
    for texts, width in ((english, english_width), (arabic, arabic_width)):
        batch = texts[:width]
        assert sum(CONSERVATIVE_TOKEN_COUNTER.count(text) for text in batch) <= ceilings.effective_batch_tokens
        assert _body_bytes(batch) <= ceilings.max_request_bytes
        # One more would have broken a ceiling, so the batch really is maximal.
        over = texts[: width + 1]
        assert (
            sum(CONSERVATIVE_TOKEN_COUNTER.count(text) for text in over) > ceilings.effective_batch_tokens
            or _body_bytes(over) > ceilings.max_request_bytes
        )


@pytest.mark.parametrize(
    "ceilings, expected_binding",
    [
        # Count wins when it is lowered below what the size bounds would allow.
        (replace(dense_gateway_ceilings(), max_texts=3), "count"),
        # Tokens win when the token budget is the smallest.
        (replace(dense_gateway_ceilings(), max_batch_tokens=MAX_EMBEDDING_TOKENS_PER_TEXT * 2), "tokens"),
        # Request bytes win when the signed envelope is the smallest.
        (replace(dense_gateway_ceilings(), max_request_bytes=4_096), "bytes"),
        # The deadline wins on a short search budget: ten seconds at the
        # declared floor rate admits far fewer tokens than the envelope does.
        (dense_gateway_ceilings(request_timeout_seconds=10), "timeout"),
    ],
)
def test_the_smallest_of_the_four_ceilings_is_the_one_that_binds(ceilings, expected_binding) -> None:
    """(2) All four ceilings are respected and the smallest always wins."""

    texts = [f"{index} {(ENGLISH * 20)[:1400]}" for index in range(64)]
    plan = plan_embedding_batches(_items(texts), ceilings=ceilings, body_bytes=_body_bytes)
    width = len(plan[0])
    batch = [item.text for item in plan[0]]

    # Whatever bound, every ceiling holds.
    assert width <= ceilings.max_texts
    assert sum(CONSERVATIVE_TOKEN_COUNTER.count(text) for text in batch) <= ceilings.effective_batch_tokens
    assert _body_bytes(batch) <= ceilings.max_request_bytes
    assert ceilings.timeout_token_budget >= sum(CONSERVATIVE_TOKEN_COUNTER.count(text) for text in batch)

    widths = {
        "count": ceilings.max_texts,
        "tokens": ceilings.max_batch_tokens,
        "bytes": ceilings.max_request_bytes,
        "timeout": ceilings.timeout_token_budget,
    }
    if expected_binding == "count":
        assert width == ceilings.max_texts
    else:
        assert width < ceilings.max_texts
    # The named ceiling really is the smallest of the comparable bounds.
    if expected_binding == "timeout":
        assert widths["timeout"] < widths["tokens"]
        assert ceilings.effective_batch_tokens == widths["timeout"]
    if expected_binding == "tokens":
        assert ceilings.effective_batch_tokens == widths["tokens"]


def test_the_deadline_ceiling_narrows_a_batch_without_any_separate_rule() -> None:
    """(4) A caller with less time left gets a narrower batch, by construction."""

    texts = [f"{index} {(ENGLISH * 20)[:1400]}" for index in range(64)]
    widths = [
        len(
            plan_embedding_batches(
                _items(texts),
                ceilings=dense_gateway_ceilings(request_timeout_seconds=timeout),
                body_bytes=_body_bytes,
            )[0]
        )
        for timeout in (5, 15, 60, MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS)
    ]
    assert widths == sorted(widths)
    assert widths[0] < widths[-1]
    # The declared floor rate must not tighten the envelope already enforced
    # at the default deadline; see the constant's two stated requirements.
    assert MIN_EMBEDDING_TOKENS_PER_SECOND * DEFAULT_EMBEDDING_REQUEST_TIMEOUT_SECONDS >= MAX_EMBEDDING_REQUEST_BYTES


def test_a_chunk_over_the_model_context_is_refused_rather_than_silently_truncated() -> None:
    """(2) The correctness half of the token bound.

    Every encode call in this repository passes ``max_length``, so a longer
    text is not rejected by the model -- it is *truncated*, and the returned
    vector describes only a prefix while the whole chunk's text is what gets
    stored beside it in Qdrant.  That is a silent, persistent retrieval
    corruption, so an over-long chunk must be refused before any dispatch.
    """

    too_long = "a" * (MAX_EMBEDDING_TOKENS_PER_TEXT + 1)
    assert CONSERVATIVE_TOKEN_COUNTER.count(too_long) > MAX_EMBEDDING_TOKENS_PER_TEXT

    with pytest.raises(EmbeddingBatchInvalid, match="exceeds the embedding model context"):
        plan_embedding_batches(_items([too_long]), ceilings=dense_gateway_ceilings(), body_bytes=_body_bytes)

    # And the provider refuses it too, before the ledger reservation is taken.
    with pytest.raises(ModalBGEEmbeddingProvider.BatchRefused):
        ModalBGEEmbeddingProvider.plan_batches([too_long])


def test_a_transported_batch_must_measure_its_real_signed_body() -> None:
    """A byte ceiling with no measurer would be a ceiling in name only."""

    with pytest.raises(EmbeddingBatchInvalid, match="must measure its body"):
        plan_embedding_batches(_items(["one"]), ceilings=dense_gateway_ceilings())
    # An in-process encoder has no request, so it needs no measurer.
    assert plan_embedding_batches(_items(["one"]), ceilings=local_encoder_ceilings())


def test_declared_ceilings_reject_a_configuration_outside_the_one_source() -> None:
    """A ceiling may be lowered per route, never raised past the declared one."""

    for invalid in (
        {"max_texts": MAX_EMBEDDING_BATCH_TEXTS + 1},
        {"max_texts": 0},
        {"max_tokens_per_text": MAX_EMBEDDING_TOKENS_PER_TEXT + 1},
        {"max_batch_tokens": MAX_EMBEDDING_BATCH_TOKENS + 1},
        {"max_request_bytes": MAX_EMBEDDING_REQUEST_BYTES + 1},
        {"request_timeout_seconds": MAX_EMBEDDING_REQUEST_TIMEOUT_SECONDS + 1},
        {"request_timeout_seconds": 0},
    ):
        with pytest.raises(EmbeddingBatchInvalid):
            replace(dense_gateway_ceilings(), **invalid)


def test_the_hybrid_route_also_respects_the_services_total_character_ceiling() -> None:
    """The hybrid route caps characters per request, not just count."""

    ceilings = hybrid_gateway_ceilings()
    assert ceilings.max_total_characters == HYBRID_SERVICE_MAX_TEXT_CHARACTERS
    narrow = EmbeddingBatchCeilings(
        max_texts=ceilings.max_texts,
        max_batch_tokens=ceilings.max_batch_tokens,
        max_tokens_per_text=ceilings.max_tokens_per_text,
        request_timeout_seconds=ceilings.request_timeout_seconds,
        max_request_bytes=ceilings.max_request_bytes,
        max_total_characters=10,
    )
    plan = plan_embedding_batches(_items(["abcd", "efgh", "ijkl"]), ceilings=narrow, body_bytes=_body_bytes)
    assert [len(batch) for batch in plan] == [2, 1]


# ---------------------------------------------------------------------------
# Moved from test_pipeline.py on 2026-10-11, when ``pipeline.pack_embedding_batches``
# and ``pack_hybrid_embedding_batches`` (thin wrappers with no production caller)
# were deleted.  The properties they pinned belong to the planner the live index
# path uses (``LibraryIndexPipeline._embed_chunks`` -> ``batched_by_identifier``
# -> ``plan_embedding_batches``), measured with each route's real signed body.
# ---------------------------------------------------------------------------


def test_the_dense_route_packs_by_exact_utf8_request_bytes_not_character_count() -> None:
    # Arabic letters occupy multiple UTF-8 bytes; two values fit separately but
    # exceed this deliberately small body budget when serialized together.
    arabic = "أ" * 50
    single_size = ModalBGEEmbeddingProvider.request_body_size([arabic])
    double_size = ModalBGEEmbeddingProvider.request_body_size([arabic, arabic])
    assert single_size < double_size
    ceilings = replace(dense_gateway_ceilings(), max_texts=64, max_request_bytes=single_size)

    plan = plan_embedding_batches(
        _items([arabic, arabic]), ceilings=ceilings, body_bytes=ModalBGEEmbeddingProvider.request_body_size
    )

    assert [[item.text for item in batch] for batch in plan] == [[arabic], [arabic]]


def test_the_dense_route_refuses_one_chunk_that_cannot_fit_before_any_dispatch() -> None:
    ceilings = replace(dense_gateway_ceilings(), max_request_bytes=32)
    with pytest.raises(ModalBGEEmbeddingProvider.BatchRefused, match="one extracted chunk"):
        plan_embedding_batches(
            _items(["أ" * 100]), ceilings=ceilings, body_bytes=ModalBGEEmbeddingProvider.request_body_size
        )


def test_the_dense_route_preserves_order_under_the_count_cap() -> None:
    ceilings = replace(dense_gateway_ceilings(), max_texts=2)
    plan = plan_embedding_batches(
        _items(["one", "two", "three"]), ceilings=ceilings, body_bytes=ModalBGEEmbeddingProvider.request_body_size
    )
    assert [[item.text for item in batch] for batch in plan] == [["one", "two"], ["three"]]


@pytest.mark.parametrize("value", ["", "   ", 7])
def test_the_planner_refuses_invalid_chunk_text(value) -> None:
    with pytest.raises(ModalBGEEmbeddingProvider.BatchRefused, match="chunk text"):
        plan_embedding_batches(
            [EmbeddingItem("c0", value)],
            ceilings=dense_gateway_ceilings(),
            body_bytes=ModalBGEEmbeddingProvider.request_body_size,
        )


def test_the_hybrid_route_enforces_signed_bytes_as_well_as_its_count() -> None:
    texts = ["نص " * 20] * 9
    limit = ModalBGEHybridEmbeddingProvider.request_body_size(texts[:2])
    ceilings = replace(ModalBGEHybridEmbeddingProvider.batch_ceilings(), max_request_bytes=limit)

    plan = ModalBGEHybridEmbeddingProvider.plan_batches(texts, ceilings=ceilings)

    assert list(map(len, plan)) == [2, 2, 2, 2, 1]
    assert [text for batch in plan for text in batch] == texts
    assert all(ModalBGEHybridEmbeddingProvider.request_body_size(batch) <= limit for batch in plan)
    with pytest.raises(ModalBGEHybridEmbeddingProvider.BatchRefused, match="one extracted chunk"):
        ModalBGEHybridEmbeddingProvider.plan_batches(["نص " * 1000], ceilings=ceilings)


# ---------------------------------------------------------------------------
# (3) Every vector reaches its own input, by identifier and never by position
# ---------------------------------------------------------------------------


def test_each_vector_is_matched_to_its_own_input_under_batching() -> None:
    """(3) Identifier, not position."""

    texts = {f"chunk-{index}": f"text {index}" for index in range(37)}
    seen: list[list[str]] = []

    def dispatch(batch: list[str]) -> list[str]:
        seen.append(list(batch))
        return [f"vector::{text}" for text in batch]

    results = ModalBGEEmbeddingProvider.batched_by_identifier(
        texts, dispatch=dispatch, ceilings=replace(dense_gateway_ceilings(), max_texts=5)
    )

    assert len(seen) == 8  # really batched, not one call per text
    assert results == {identifier: f"vector::{text}" for identifier, text in texts.items()}


def test_each_vector_still_reaches_its_own_input_when_the_plan_is_reordered() -> None:
    """(3) The identifier property, proved by reordering the plan.

    If anything downstream merged results by list position, this is the test
    that catches it: the batches are dispatched back to front, so position and
    identity disagree everywhere.  Mixing one chunk's vector onto another
    chunk's text is a silent retrieval corruption that poisons the index
    persistently, and no throughput or latency test would ever see it.
    """

    items = _items([f"text {index}" for index in range(20)])
    ceilings = replace(dense_gateway_ceilings(), max_texts=4)
    plan = plan_embedding_batches(items, ceilings=ceilings, body_bytes=_body_bytes)

    forward = embed_batched(
        items,
        ceilings=ceilings,
        body_bytes=_body_bytes,
        dispatch=lambda batch: [f"vector::{item.text}" for item in batch],
        plan=plan,
    )
    reversed_plan = embed_batched(
        items,
        ceilings=ceilings,
        body_bytes=_body_bytes,
        dispatch=lambda batch: [f"vector::{item.text}" for item in batch],
        plan=list(reversed(plan)),
    )

    assert forward == reversed_plan
    assert ordered_results(items, reversed_plan) == [f"vector::{item.text}" for item in items]
    for item in items:
        assert reversed_plan[item.identifier] == f"vector::{item.text}"


def test_duplicate_or_empty_identifiers_are_refused_before_any_dispatch() -> None:
    """An identifier that is not unique cannot carry a pairing at all."""

    with pytest.raises(EmbeddingBatchInvalid, match="identifiers must be unique"):
        plan_embedding_batches(
            [EmbeddingItem("same", "one"), EmbeddingItem("same", "two")],
            ceilings=local_encoder_ceilings(),
        )
    with pytest.raises(EmbeddingBatchInvalid, match="identifier is invalid"):
        plan_embedding_batches([EmbeddingItem("", "one")], ceilings=local_encoder_ceilings())


def test_a_short_provider_response_is_a_dependency_failure_not_a_silent_shift() -> None:
    """A provider returning fewer vectors must never shift the remainder."""

    items = _items(["one", "two", "three"])
    with pytest.raises(EmbeddingResultMismatch):
        embed_batched(
            items,
            ceilings=local_encoder_ceilings(),
            dispatch=lambda batch: [[1.0]] * (len(batch) - 1),
        )


# ---------------------------------------------------------------------------
# (4) Partial failure retries only the failed portion
# ---------------------------------------------------------------------------


def test_a_failure_retries_only_the_failed_portion_of_the_batch() -> None:
    """(4) Only the failed portion.

    A wider batch loses more when one item fails.  If the whole batch were
    re-sent, a wider batch would cost *more* per document -- and, because the
    cost ledger accounts per HTTP call, more paid units too -- which inverts
    the reason for batching.  The failing batch is bisected instead, so the
    halves that were fine are never paid for twice.
    """

    items = _items([f"text {index}" for index in range(8)])
    attempts: list[list[str]] = []
    failures = {"text 5"}

    def dispatch(batch: tuple[EmbeddingItem, ...]):
        texts = [item.text for item in batch]
        attempts.append(texts)
        if len(texts) > 1 and failures.intersection(texts):
            raise BGEProviderUnavailable("gateway is unreachable")
        return [f"vector::{text}" for text in texts]

    results = embed_batched(
        items,
        ceilings=local_encoder_ceilings(),
        dispatch=dispatch,
        retry_on=(BGEProviderUnavailable,),
    )

    assert results == {item.identifier: f"vector::{item.text}" for item in items}
    # The whole batch was tried once, then only the halves containing the bad
    # item were re-sent.  No half that already succeeded was sent twice.
    assert attempts[0] == [item.text for item in items]
    assert ["text 0", "text 1", "text 2", "text 3"] in attempts
    assert attempts.count(["text 0", "text 1", "text 2", "text 3"]) == 1
    # Bisection, not re-sending the batch: the first attempt is never repeated.
    assert attempts.count([item.text for item in items]) == 1
    # It converged on the single bad item rather than giving up on its half.
    assert ["text 5"] in attempts


def test_an_item_that_always_fails_propagates_instead_of_retrying_forever() -> None:
    """Bisection is bounded; a genuinely broken item is not retried for ever."""

    items = _items([f"text {index}" for index in range(8)])
    attempts: list[int] = []

    def dispatch(batch: tuple[EmbeddingItem, ...]):
        attempts.append(len(batch))
        raise HybridEmbeddingUnavailable("hybrid gateway is unreachable")

    with pytest.raises(HybridEmbeddingUnavailable):
        embed_batched(
            items,
            ceilings=local_encoder_ceilings(),
            dispatch=dispatch,
            retry_on=(HybridEmbeddingUnavailable,),
            retry_max_depth=2,
        )
    assert attempts == [8, 4, 2]
    assert EMBEDDING_RETRY_MAX_DEPTH >= 1


def test_a_failure_the_caller_did_not_name_is_never_retried() -> None:
    """The retry set is the caller's, which keeps a ledger refusal out of it.

    An exhausted paid budget must stop the work, never be multiplied by a
    retry.  ``retry_on`` therefore defaults to nothing, and each provider names
    only its own transient transport failures.
    """

    items = _items([f"text {index}" for index in range(4)])
    attempts: list[int] = []

    class LedgerRefusedLookalike(RuntimeError):
        pass

    def dispatch(batch: tuple[EmbeddingItem, ...]):
        attempts.append(len(batch))
        raise LedgerRefusedLookalike("ledger_category_exhausted")

    with pytest.raises(LedgerRefusedLookalike):
        embed_batched(items, ceilings=local_encoder_ceilings(), dispatch=dispatch)
    assert attempts == [4]

    for route in (ModalBGEEmbeddingProvider, ModalBGEHybridEmbeddingProvider):
        assert route.RETRYABLE_FAILURES
        assert all(issubclass(failure, RuntimeError) for failure in route.RETRYABLE_FAILURES)
        assert all("Ledger" not in failure.__name__ for failure in route.RETRYABLE_FAILURES)
    assert BGEProviderResponseError in ModalBGEEmbeddingProvider.RETRYABLE_FAILURES


# ---------------------------------------------------------------------------
# Ledger accounting: fewer, wider calls consume fewer units for the same work
# ---------------------------------------------------------------------------


def test_widening_the_hybrid_batch_halves_the_ledger_units_per_document() -> None:
    """One gateway call is one ledger unit, so width is the cost lever.

    ``paid_call_guard("embedding")`` reserves one unit per HTTP call regardless
    of how many texts the call carries.  The hybrid route's old hardcoded eight
    therefore charged two units for work that fits in one.
    """

    chunks = [f"chunk {index}" for index in range(64)]
    at_eight = len(
        ModalBGEHybridEmbeddingProvider.plan_batches(
            chunks, ceilings=replace(hybrid_gateway_ceilings(), max_texts=8)
        )
    )
    now = len(ModalBGEHybridEmbeddingProvider.plan_batches(chunks))

    assert at_eight == 8 and now == 4
    assert now * 2 == at_eight
