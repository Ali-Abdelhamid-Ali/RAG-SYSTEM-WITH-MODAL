"""Acceptance tests for the single prompt-budget module.

These tests are deliberately offline: no provider HTTP is permitted, and an
autouse guard fails the test if any outbound request is attempted.
"""
from __future__ import annotations

import ast
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import httpx
import pytest
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import Whitespace

from scr.prompt_budget import (
    CONSERVATIVE_TOKEN_COUNTER,
    IMAGE_CONTEXT_RESERVE_TOKENS,
    MAX_ANSWER_TOKENS,
    MAX_ANSWER_TOKENS_CEILING,
    MAX_SERVING_CONTEXT_TOKENS,
    MIN_ANSWER_TOKENS,
    MIN_PROMPT_INPUT_TOKENS,
    MIN_SERVING_CONTEXT_TOKENS,
    PromptBudgetExceeded,
    SERVING_CONTEXT_TOKENS,
    TEMPLATE_OVERHEAD_TOKENS,
    ConservativeUtf8TokenCounter,
    assert_prompt_fits_serving_window,
    input_token_capacity,
    prompt_envelope_tokens,
    truncate_to_token_budget,
)
from scr.stores.library.medmo_prompt_tokenizer import (
    MEDMO_PROMPT_TOKENIZER_REVISION,
    load_enabled_medmo_prompt_token_counter,
    resolve_prompt_token_counter,
)

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_SOURCE_ROOT = _REPOSITORY_ROOT / "scr"

# ``scr/gpu_modal`` is the separately deployed inference service, not the
# monolith.  It is the *producer* of the serving window and legitimately
# declares it; every application module must consume it instead.
_SERVING_SIDE = _SOURCE_ROOT / "gpu_modal"
_BUDGET_MODULE = _SOURCE_ROOT / "prompt_budget.py"

# Seven whitespace-separated words each, so an exact word-level counter
# charges them identically while their UTF-8 byte lengths differ sharply.
_ARABIC_SENTENCE = "الشبكية هي الطبقة الحساسة للضوء داخل العين"
_ENGLISH_SENTENCE = "the retina is light sensitive inner layer"


@pytest.fixture(autouse=True)
def forbid_provider_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """No paid provider call may happen while budgeting is under test."""

    def refuse(*_args: object, **_kwargs: object) -> None:
        pytest.fail("HTTP must not run")

    monkeypatch.setattr(httpx.Client, "send", refuse)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)


def _application_modules() -> list[Path]:
    return [
        path
        for path in _SOURCE_ROOT.rglob("*.py")
        if _SERVING_SIDE not in path.parents
        and path != _BUDGET_MODULE
        and "build" not in path.parts
    ]


def _exact_counter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """An exact chat-template counter over a bilingual word-level vocabulary.

    The real MedMO artifacts are not in the repository, so the exact-counter
    *seam* is exercised with a hash-pinned local tokenizer.  What matters for
    these tests is that an exact counter renders the pinned chat template and
    returns a real token count, not that it is the production vocabulary.
    """
    vocabulary = {"[UNK]": 0, "<eos>": 1, "system": 2, "user": 3, "assistant": 4}
    for word in (_ARABIC_SENTENCE + " " + _ENGLISH_SENTENCE).split():
        vocabulary.setdefault(word, len(vocabulary))
    tokenizer = Tokenizer(WordLevel(vocabulary, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    tokenizer_path = tmp_path / "tokenizer.json"
    tokenizer.save(str(tokenizer_path))
    config_path = tmp_path / "tokenizer_config.json"
    config_path.write_text(
        json.dumps(
            {
                "tokenizer_class": "Qwen2Tokenizer",
                "eos_token": "<eos>",
                "pad_token": "[UNK]",
                "additional_special_tokens": ["<eos>"],
                "add_bos_token": False,
            }
        ),
        encoding="utf-8",
    )
    template_path = tmp_path / "chat_template.jinja"
    template_path.write_text(
        "{% for message in messages %}{{ message['role'] }}:{{ message['content'] }}\n"
        "{% endfor %}{% if add_generation_prompt %}assistant:{% endif %}",
        encoding="utf-8",
    )
    monkeypatch.setenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_ENABLED", "true")
    monkeypatch.setenv(
        "RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_REVISION", MEDMO_PROMPT_TOKENIZER_REVISION
    )
    for name, path in {
        "TOKENIZER": tokenizer_path,
        "TOKENIZER_CONFIG": config_path,
        "CHAT_TEMPLATE": template_path,
    }.items():
        monkeypatch.setenv(f"RAVEN_LIBRARY_EXACT_MEDMO_{name}_PATH", str(path))
        monkeypatch.setenv(
            f"RAVEN_LIBRARY_EXACT_MEDMO_{name}_SHA256",
            sha256(path.read_bytes()).hexdigest(),
        )
    counter = load_enabled_medmo_prompt_token_counter()
    assert counter is not None
    return counter


# ---------------------------------------------------------------------------
# The proven serving window
# ---------------------------------------------------------------------------


def test_the_serving_window_matches_the_window_the_deployed_server_is_launched_with() -> None:
    """The budget may never exceed the window SGLang is actually given.

    The live generation app is ``rag-query-path-inference``, which launches
    SGLang with ``--context-length sglang_context_length``.  The API budget is
    therefore bounded by that setting's default, not by the 24576 belonging to
    the separate, undeployed MedMO FP8 app.
    """
    from scr.gpu_modal.query_path_inference.config import QueryPathSettings

    launched = QueryPathSettings.model_fields["sglang_context_length"].default
    assert launched == 8_192
    assert SERVING_CONTEXT_TOKENS <= launched, (
        "the prompt budget must never exceed the proven serving window"
    )
    assert MIN_SERVING_CONTEXT_TOKENS <= SERVING_CONTEXT_TOKENS <= MAX_SERVING_CONTEXT_TOKENS


def test_every_reserve_fits_inside_the_proven_window() -> None:
    assert MAX_ANSWER_TOKENS + TEMPLATE_OVERHEAD_TOKENS + IMAGE_CONTEXT_RESERVE_TOKENS < SERVING_CONTEXT_TOKENS
    assert input_token_capacity() > 0
    # An image must cost the processor-derived reserve, not a flat guess.
    assert IMAGE_CONTEXT_RESERVE_TOKENS == 1_664
    assert input_token_capacity(image_reserve_tokens=IMAGE_CONTEXT_RESERVE_TOKENS) == (
        SERVING_CONTEXT_TOKENS
        - MAX_ANSWER_TOKENS
        - TEMPLATE_OVERHEAD_TOKENS
        - IMAGE_CONTEXT_RESERVE_TOKENS
    )


# ---------------------------------------------------------------------------
# (d) A prompt wider than the window is rejected before dispatch
# ---------------------------------------------------------------------------


def test_a_prompt_wider_than_the_serving_window_is_rejected_before_dispatch() -> None:
    oversized = (("system", "policy"), ("user", "ا" * (SERVING_CONTEXT_TOKENS * 4)))
    with pytest.raises(PromptBudgetExceeded):
        assert_prompt_fits_serving_window(oversized)


def test_a_prompt_inside_the_window_is_admitted_and_reports_its_cost() -> None:
    tokens = assert_prompt_fits_serving_window((("system", "policy"), ("user", "hello")))
    assert tokens > 0
    assert tokens + MAX_ANSWER_TOKENS <= SERVING_CONTEXT_TOKENS


def test_the_image_reserve_is_withheld_before_admission() -> None:
    """The same text can fit without an image and not fit with one."""
    capacity = input_token_capacity()
    filler = "a" * (capacity - TEMPLATE_OVERHEAD_TOKENS - 200)
    messages = (("user", filler),)
    assert_prompt_fits_serving_window(messages)
    with pytest.raises(PromptBudgetExceeded):
        assert_prompt_fits_serving_window(
            messages, image_reserve_tokens=IMAGE_CONTEXT_RESERVE_TOKENS
        )


# ---------------------------------------------------------------------------
# (a) Arabic and English of the same token count get the same decision
# ---------------------------------------------------------------------------


def test_arabic_and_english_of_the_same_token_count_get_the_same_budget_decision(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This is the defect that made Arabic budgeting incoherent.

    Under the exact serving counter, two prompts of equal token cost must
    receive an identical admit/reject decision regardless of script.  Under the
    old word/punctuation estimate they did not, because an Arabic word costs
    several BPE tokens while the estimate charged it one.
    """
    counter = _exact_counter(monkeypatch, tmp_path)
    arabic = (("user", _ARABIC_SENTENCE),)
    english = (("user", _ENGLISH_SENTENCE),)

    assert counter.count(_ARABIC_SENTENCE) == counter.count(_ENGLISH_SENTENCE)
    assert prompt_envelope_tokens(arabic, counter) == prompt_envelope_tokens(english, counter)

    # The same decision at every budget around the shared cost, including the
    # exact boundary in both directions.
    cost = prompt_envelope_tokens(arabic, counter)
    for window in (cost - 1, cost, cost + 1):
        def decide(messages: tuple[tuple[str, str], ...]) -> bool:
            try:
                assert_prompt_fits_serving_window(
                    messages,
                    counter=counter,
                    serving_context_tokens=window,
                    max_answer_tokens=0,
                )
            except PromptBudgetExceeded:
                return False
            return True

        assert decide(arabic) == decide(english)


def test_the_offline_word_estimate_is_not_used_for_any_serving_budget() -> None:
    """``count_tokens`` must stay out of every serving path.

    It is retained only for offline chunk sizing.  For Arabic it reports a
    fraction of the real cost, so a serving budget built on it can overflow.
    """
    from scr.stores.documents.token_count import count_tokens

    word_estimate = count_tokens(_ARABIC_SENTENCE)
    conservative = CONSERVATIVE_TOKEN_COUNTER.count(_ARABIC_SENTENCE)
    # The historical incoherence: the two estimators disagree by a large
    # factor for Arabic, yet both used to be compared to the same ceiling.
    assert conservative > word_estimate * 5

    serving_consumers = [
        _SOURCE_ROOT / "stores" / "library" / "retrieval_context.py",
        _SOURCE_ROOT / "stores" / "library" / "evaluation_runtime.py",
        _SOURCE_ROOT / "stores" / "Orchestration" / "memory_store.py",
        # The live chat answer path.  ``stores/Orchestration/graph.py`` held
        # this place until the legacy RAG graph was retired on 2026-10-06.
        _SOURCE_ROOT / "integrations" / "raven_chat_service.py",
        _SOURCE_ROOT / "integrations" / "vision_context_policy.py",
        _SOURCE_ROOT / "integrations" / "raven_job_service.py",
        _BUDGET_MODULE,
    ]
    for path in serving_consumers:
        assert "from scr.stores.documents.token_count import" not in path.read_text(
            encoding="utf-8"
        ), f"{path} must not budget a served prompt with the offline word estimate"

    # The module says so itself, so a future reader cannot miss it.
    docstring = ast.get_docstring(
        ast.parse((_SOURCE_ROOT / "stores" / "documents" / "token_count.py").read_text())
    )
    assert docstring is not None and "NEVER valid for a serving prompt budget" in docstring


# ---------------------------------------------------------------------------
# (b) The fallback never disagrees in the permissive direction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        _ARABIC_SENTENCE,
        _ENGLISH_SENTENCE,
        "",
        "a",
        "ا",
        "retina الشبكية mixed script 123 !?",
        _ARABIC_SENTENCE * 7,
    ],
)
def test_the_fallback_is_never_more_permissive_than_the_exact_counter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str
) -> None:
    """A UTF-8 byte bound can only over-charge, never under-charge.

    This is the property that makes the fallback safe: substituting it can
    shrink what fits, but it can never admit a prompt the exact counter would
    have rejected.
    """
    exact = _exact_counter(monkeypatch, tmp_path)
    assert CONSERVATIVE_TOKEN_COUNTER.count(text) >= exact.count(text)


def test_the_fallback_envelope_is_never_cheaper_than_the_exact_envelope(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    exact = _exact_counter(monkeypatch, tmp_path)
    for messages in (
        (("user", _ARABIC_SENTENCE),),
        (("system", "policy"), ("user", _ARABIC_SENTENCE), ("assistant", _ENGLISH_SENTENCE)),
    ):
        assert prompt_envelope_tokens(messages, CONSERVATIVE_TOKEN_COUNTER) >= prompt_envelope_tokens(
            messages, exact
        )


def test_an_exact_count_is_never_inflated_by_the_template_estimate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The exact counter renders the real template; nothing may be added."""
    exact = _exact_counter(monkeypatch, tmp_path)
    messages = (("system", "policy"), ("user", _ARABIC_SENTENCE))
    assert prompt_envelope_tokens(messages, exact, 999) == exact.count_messages(messages)


def test_an_unavailable_tokenizer_falls_back_conservatively_and_reports_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing artifacts must degrade, not break the process, and be recorded."""
    for name in (
        "RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_ENABLED",
        "RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_REVISION",
        "RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_PATH",
        "RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_SHA256",
    ):
        monkeypatch.delenv(name, raising=False)

    recorded: list[tuple[str, dict[str, object]]] = []
    import scr.stores.library.medmo_prompt_tokenizer as prompt_tokenizer

    monkeypatch.setattr(
        prompt_tokenizer,
        "log_metric",
        lambda event, **fields: recorded.append((event, fields)) or True,
    )

    counter = resolve_prompt_token_counter()
    assert isinstance(counter, ConservativeUtf8TokenCounter)
    assert recorded and recorded[0][0] == "prompt_tokenizer_fallback"
    assert recorded[0][1]["counter"] == "conservative_utf8"


def test_the_exact_counter_is_the_default_and_the_flag_still_forces_the_old_behaviour(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    counter = _exact_counter(monkeypatch, tmp_path)
    assert counter is not None

    # Default (flag absent) must still select the exact counter.
    monkeypatch.delenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_ENABLED", raising=False)
    assert load_enabled_medmo_prompt_token_counter() is not None
    assert not isinstance(resolve_prompt_token_counter(), ConservativeUtf8TokenCounter)

    # The flag is inverted, not removed: false still forces the fallback.
    monkeypatch.setenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_ENABLED", "false")
    assert load_enabled_medmo_prompt_token_counter() is None
    assert isinstance(resolve_prompt_token_counter(), ConservativeUtf8TokenCounter)


def test_an_explicit_opt_in_still_refuses_an_unpinned_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An operator who asked for exact budgeting is never silently downgraded."""
    _exact_counter(monkeypatch, tmp_path)
    monkeypatch.setenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_REVISION", "unreviewed")
    with pytest.raises(ValueError, match="revision"):
        load_enabled_medmo_prompt_token_counter()


# ---------------------------------------------------------------------------
# Single truncation implementation
# ---------------------------------------------------------------------------


def test_truncation_returns_a_prefix_whose_own_cost_was_measured() -> None:
    """The returned string, not an unstripped candidate, is what was checked."""
    text = _ARABIC_SENTENCE
    for budget in range(0, CONSERVATIVE_TOKEN_COUNTER.count(text) + 2):
        result = truncate_to_token_budget(text, budget, CONSERVATIVE_TOKEN_COUNTER)
        assert CONSERVATIVE_TOKEN_COUNTER.count(result) <= budget
        assert text.startswith(result.rstrip())


def test_truncation_is_declared_exactly_once_in_the_application_tree() -> None:
    """(c) No module may carry its own copy of the truncation loop."""
    definitions: list[str] = []
    for path in _application_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in {
                "_truncate_tokens",
                "truncate_to_token_budget",
            }:
                definitions.append(f"{path.relative_to(_REPOSITORY_ROOT)}:{node.lineno}")
    assert definitions == [], (
        "truncation must only be defined in scr/prompt_budget.py; found "
        f"{definitions}"
    )

    budget_tree = ast.parse(_BUDGET_MODULE.read_text(encoding="utf-8"))
    owned = [
        node.name
        for node in ast.walk(budget_tree)
        if isinstance(node, ast.FunctionDef) and node.name == "truncate_to_token_budget"
    ]
    assert owned == ["truncate_to_token_budget"]


# ---------------------------------------------------------------------------
# (c) No module declares its own window / overhead / image reserve
# ---------------------------------------------------------------------------


def test_no_application_module_declares_its_own_serving_window() -> None:
    """The undeployed 24576 window must not reappear anywhere in the monolith."""
    offenders = [
        str(path.relative_to(_REPOSITORY_ROOT))
        for path in _application_modules()
        if re.search(r"\b24_?576\b", path.read_text(encoding="utf-8"))
    ]
    assert offenders == [], f"stale 24576 serving window still declared in {offenders}"


def test_the_budget_constants_are_assigned_only_in_the_budget_module() -> None:
    """Every window/overhead/reserve constant has exactly one declaration site."""
    guarded = {
        "MEDMO_QWEN_MAX_PIXELS",
        "MEDMO_QWEN_PATCH_SIZE",
        "MEDMO_QWEN_MERGE_SIZE",
        "MEDMO_QWEN_MAX_VISUAL_TOKENS",
        "MEDMO_QWEN_VISUAL_FRAMING_TOKENS",
        "MEDMO_QWEN_VISUAL_CONTEXT_RESERVE",
        "SERVING_CONTEXT_TOKENS",
        "MAX_ANSWER_TOKENS",
        "TEMPLATE_OVERHEAD_TOKENS",
        "IMAGE_CONTEXT_RESERVE_TOKENS",
        "MIN_ANSWER_TOKENS",
        "MAX_ANSWER_TOKENS_CEILING",
        "MIN_PROMPT_INPUT_TOKENS",
    }
    offenders: list[str] = []
    for path in _application_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in guarded:
                    offenders.append(
                        f"{path.relative_to(_REPOSITORY_ROOT)}:{node.lineno}:{target.id}"
                    )
    assert offenders == [], (
        "these constants must be imported from scr/prompt_budget.py, not declared: "
        f"{offenders}"
    )


_RETIRED_BUDGET_ALIASES = {
    # Published by the legacy RAG graph (``scr/stores/Orchestration/graph.py``)
    # until it was retired on 2026-10-06.
    "MEDMO_CONTEXT_LENGTH": "SERVING_CONTEXT_TOKENS",
    "MEDMO_IMAGE_TOKEN_RESERVE": "IMAGE_CONTEXT_RESERVE_TOKENS",
    "MEDMO_TEMPLATE_TOKEN_RESERVE": "TEMPLATE_OVERHEAD_TOKENS",
}


def test_the_legacy_aliases_resolve_to_the_single_source() -> None:
    """Modules that still publish the old names must forward, not redefine.

    The live re-export is checked by value.  The retired graph aliases are
    checked structurally over every application module: should one be
    declared again it must be bound to the ``scr.prompt_budget`` name it
    replaced, never to a literal or another expression.
    """
    from scr.integrations import vision_context_policy

    assert (
        vision_context_policy.MEDMO_QWEN_VISUAL_CONTEXT_RESERVE
        == IMAGE_CONTEXT_RESERVE_TOKENS
    )
    offenders: list[str] = []
    for path in _application_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in _RETIRED_BUDGET_ALIASES:
                    expected = _RETIRED_BUDGET_ALIASES[target.id]
                    if not (isinstance(node.value, ast.Name) and node.value.id == expected):
                        offenders.append(f"{path.relative_to(_REPOSITORY_ROOT)}:{node.lineno}:{target.id}")
    assert offenders == [], f"a retired budget alias must forward its single source: {offenders}"


def test_the_library_assembler_defaults_to_the_proven_window() -> None:
    import inspect

    from scr.stores.library.retrieval_context import (
        NativeLibraryContextAssembler,
        build_source_grounded_prompt,
    )

    signature = inspect.signature(NativeLibraryContextAssembler.__init__)
    assert signature.parameters["serving_context_tokens"].default == SERVING_CONTEXT_TOKENS
    prompt_signature = inspect.signature(build_source_grounded_prompt)
    assert (
        prompt_signature.parameters["template_overhead_tokens"].default
        == TEMPLATE_OVERHEAD_TOKENS
    )


# ---------------------------------------------------------------------------
# The answer reservation is bounded (M4.10, MVP-2.5)
# ---------------------------------------------------------------------------


def _import_budget_with(**overrides: str) -> subprocess.CompletedProcess[str]:
    """Import ``scr.prompt_budget`` in a fresh interpreter with ``overrides``.

    Every budget variable is set explicitly, so a developer ``.env`` that
    ``scr.helper`` loads (``load_dotenv`` never overrides a set variable)
    cannot change the outcome.
    """
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(_REPOSITORY_ROOT),
        "MEDMO_CONTEXT_LENGTH": "8192",
        "MEDMO_DEFAULT_MAX_NEW_TOKENS": "512",
        "MEDMO_TEMPLATE_TOKEN_RESERVE": "128",
    }
    environment.update(overrides)
    return subprocess.run(
        [sys.executable, "-c", "import scr.prompt_budget"],
        cwd=_REPOSITORY_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize("value", ["63", "2049"])
def test_the_answer_reservation_bounds_are_enforced_at_import(value: str) -> None:
    """An unbounded reservation used to zero the input capacity silently."""
    result = _import_budget_with(MEDMO_DEFAULT_MAX_NEW_TOKENS=value)
    assert result.returncode != 0
    assert "MEDMO_DEFAULT_MAX_NEW_TOKENS must be 64..2048" in result.stderr
    # Names and bounds only: the configured value never appears in the
    # refusal line itself.
    refusal = [line for line in result.stderr.splitlines() if "RuntimeError" in line]
    assert refusal and all(value not in line for line in refusal)


@pytest.mark.parametrize("value", ["64", "512", "2048"])
def test_every_reservation_inside_the_bounds_imports(value: str) -> None:
    result = _import_budget_with(MEDMO_DEFAULT_MAX_NEW_TOKENS=value)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("window", "reservation", "accepted"),
    [
        # 2048 + 128 + 1664 + 1024 = 4864 > 4096.
        ("4096", "2048", False),
        # 512 + 128 + 1664 + 1024 = 3328 <= 4096.
        ("4096", "512", True),
        # 4864 <= 8192.
        ("8192", "2048", True),
    ],
)
def test_the_reservation_must_leave_minimum_prompt_input(
    window: str, reservation: str, accepted: bool
) -> None:
    result = _import_budget_with(
        MEDMO_CONTEXT_LENGTH=window, MEDMO_DEFAULT_MAX_NEW_TOKENS=reservation
    )
    if accepted:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "leaves less than MIN_PROMPT_INPUT_TOKENS" in result.stderr
        refusal = [line for line in result.stderr.splitlines() if "RuntimeError" in line]
        assert refusal and all(reservation not in line and window not in line for line in refusal)


def test_default_capacity_is_unchanged() -> None:
    """M4.10 adds bounds only; the reviewed defaults are byte-for-byte the same."""
    assert MAX_ANSWER_TOKENS == 512
    assert input_token_capacity() == 8192 - 512 - 128 == 7_552
    assert MIN_ANSWER_TOKENS == 64
    assert MAX_ANSWER_TOKENS_CEILING == 2_048
    assert MIN_PROMPT_INPUT_TOKENS == 1_024
    assert (
        MAX_ANSWER_TOKENS
        + TEMPLATE_OVERHEAD_TOKENS
        + IMAGE_CONTEXT_RESERVE_TOKENS
        + MIN_PROMPT_INPUT_TOKENS
        <= MIN_SERVING_CONTEXT_TOKENS
    )
