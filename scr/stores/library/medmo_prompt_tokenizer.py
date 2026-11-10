"""Exact MedMO prompt budgeting from hash-pinned local artifacts.

The exact serving tokenizer is the **default** prompt counter.  Approximating a
BPE prompt is what made Arabic budgeting incoherent: a word/punctuation regex
count underestimates a real Arabic prompt and can overflow the server, while a
UTF-8 byte bound over-reserves it by roughly an order of magnitude.  Rendering
the pinned chat template removes the guess entirely.

The tokenizer is built only from operator-supplied, hash-verified artifacts
(tokenizer JSON, tokenizer configuration, chat template) from the deployed
MedMO revision.  It never downloads a model or tokenizer.

If those artifacts are unavailable the system must still serve, so
``resolve_prompt_token_counter`` falls back to ``ConservativeUtf8TokenCounter``
and reports the fallback through safe logging.  That fallback is conservative
by construction: UTF-8 byte length is an upper bound on BPE token count, so it
can only shrink what fits.  A fallback must never be more permissive than the
exact counter would have been.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Sequence

from scr.observability import log_metric
from scr.prompt_budget import CONSERVATIVE_TOKEN_COUNTER, TokenCounter

from .contracts import LibraryConflict


MEDMO_PROMPT_TOKENIZER_REVISION = "62de7b624e08532f20245296a4fd91d26a8da1a5"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MAX_TOKENIZER_BYTES = 64 * 1024 * 1024
_MAX_CONFIG_BYTES = 128 * 1024
_MAX_TEMPLATE_BYTES = 128 * 1024


@dataclass(frozen=True, slots=True)
class MedMoChatTemplateTokenCounter:
    """Count raw fragments and complete chat-template envelopes exactly."""

    _tokenizer: object
    tokenizer_sha256: str
    tokenizer_config_sha256: str
    chat_template_sha256: str
    revision: str

    def count(self, text: str) -> int:
        if not isinstance(text, str):
            raise LibraryConflict("prompt text is invalid")
        ids = self._tokenizer.encode(text, add_special_tokens=False)
        if not isinstance(ids, list) or not all(isinstance(item, int) for item in ids):
            raise LibraryConflict("MedMO tokenizer returned invalid token ids")
        return len(ids)

    def count_messages(self, messages: Sequence[tuple[str, str]]) -> int:
        rendered = []
        for role, content in messages:
            if role not in {"system", "user", "assistant"} or not isinstance(content, str):
                raise LibraryConflict("prompt messages are invalid")
            rendered.append({"role": role, "content": content})
        try:
            encoded = self._tokenizer.apply_chat_template(
                rendered,
                tokenize=True,
                add_generation_prompt=True,
                truncation=False,
                padding=False,
            )
        except Exception as error:
            raise LibraryConflict("MedMO chat template rendering failed") from error
        ids = encoded.get("input_ids") if hasattr(encoded, "get") else encoded
        if not isinstance(ids, list) or not all(isinstance(item, int) for item in ids):
            raise LibraryConflict("MedMO chat template returned invalid token ids")
        return len(ids)


def load_enabled_medmo_prompt_token_counter() -> MedMoChatTemplateTokenCounter | None:
    """Load the exact counter from hash-verified artifacts, or return ``None``.

    Exact budgeting is now the default: the flag
    ``RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_ENABLED`` is no longer required to
    turn it on, and an unconfigured deployment attempts the exact counter.

    The flag still works and still forces the old approximate behaviour when
    explicitly set false.  Its remaining job is to decide how a *failure* is
    reported, which is the difference between an operator intent and an
    unconfigured host:

    * explicitly enabled -> a missing, unpinned, or tampered artifact raises,
      because the operator asked for exact budgeting and must not be given a
      silent approximation instead;
    * left at the default -> the same condition returns ``None`` so the process
      still starts.  The caller substitutes the conservative upper bound, which
      is stricter than the exact counter, never more permissive.

    Returning ``None`` therefore means "no exact counter available"; callers
    must obtain their counter through ``resolve_prompt_token_counter`` so the
    fallback is applied and recorded in one place.
    """
    raw = os.getenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_ENABLED")
    explicit = raw is not None and raw.strip() != ""
    enabled = raw.strip().lower() if explicit else "true"
    if enabled in {"false", "0", "no", "off"}:
        return None
    if enabled not in {"true", "1", "yes", "on"}:
        raise ValueError("exact MedMO tokenizer enable flag is invalid")
    try:
        revision = os.getenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_REVISION", "").strip()
        if revision != MEDMO_PROMPT_TOKENIZER_REVISION:
            raise ValueError("exact MedMO tokenizer revision is not pinned")
        tokenizer_raw = _read_pinned("TOKENIZER", _MAX_TOKENIZER_BYTES)
        config_raw = _read_pinned("TOKENIZER_CONFIG", _MAX_CONFIG_BYTES)
        template_raw = _read_pinned("CHAT_TEMPLATE", _MAX_TEMPLATE_BYTES)
        try:
            tokenizer = _build_verified_fast_tokenizer(
                tokenizer_raw=tokenizer_raw, config_raw=config_raw, template_raw=template_raw,
            )
        except (ImportError, UnicodeDecodeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError("exact MedMO tokenizer is unavailable") from error
    except ValueError:
        if explicit:
            raise
        # Unconfigured host: degrade to the conservative bound rather than
        # refusing to start.  ``resolve_prompt_token_counter`` records it.
        return None
    return MedMoChatTemplateTokenCounter(
        _tokenizer=tokenizer,
        tokenizer_sha256=sha256(tokenizer_raw).hexdigest(),
        tokenizer_config_sha256=sha256(config_raw).hexdigest(),
        chat_template_sha256=sha256(template_raw).hexdigest(),
        revision=revision,
    )


def _read_pinned(name: str, maximum: int) -> bytes:
    expected = os.getenv(f"RAVEN_LIBRARY_EXACT_MEDMO_{name}_SHA256", "").strip().lower()
    if _SHA256.fullmatch(expected) is None:
        raise ValueError("exact MedMO tokenizer artifact hash is invalid")
    try:
        path = Path(os.environ[f"RAVEN_LIBRARY_EXACT_MEDMO_{name}_PATH"])
        if not path.is_file() or path.stat().st_size > maximum:
            raise ValueError("artifact unavailable")
        raw = path.read_bytes()
    except (KeyError, OSError, ValueError) as error:
        raise ValueError("exact MedMO tokenizer artifact is unavailable") from error
    if sha256(raw).hexdigest() != expected:
        raise ValueError("exact MedMO tokenizer artifact hash mismatch")
    return raw


def _build_verified_fast_tokenizer(*, tokenizer_raw: bytes, config_raw: bytes, template_raw: bytes) -> object:
    """Construct from verified bytes only; never reopen a mutable artifact path."""
    try:
        config = json.loads(config_raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError("exact MedMO tokenizer configuration is invalid") from error
    if not isinstance(config, dict) or config.get("tokenizer_class") != "Qwen2Tokenizer":
        raise ValueError("exact MedMO tokenizer configuration is invalid")
    kwargs: dict[str, object] = {}
    for name in ("bos_token", "eos_token", "pad_token", "unk_token"):
        value = config.get(name)
        if value is not None and not isinstance(value, str):
            raise ValueError("exact MedMO tokenizer configuration is invalid")
        if isinstance(value, str):
            kwargs[name] = value
    additional = config.get("additional_special_tokens", [])
    if not isinstance(additional, list) or not all(isinstance(item, str) for item in additional):
        raise ValueError("exact MedMO tokenizer configuration is invalid")
    kwargs["additional_special_tokens"] = additional
    for name in ("add_bos_token", "add_prefix_space", "clean_up_tokenization_spaces", "split_special_tokens"):
        value = config.get(name)
        if value is not None and not isinstance(value, bool):
            raise ValueError("exact MedMO tokenizer configuration is invalid")
        if isinstance(value, bool):
            kwargs[name] = value
    try:
        from tokenizers import Tokenizer
        from transformers import PreTrainedTokenizerFast

        backend = Tokenizer.from_str(tokenizer_raw.decode("utf-8"))
        # A cached tokenizer JSON can contain persisted truncation or padding.
        # Prompt budgeting must observe the complete rendered request instead.
        backend.no_truncation()
        backend.no_padding()
        tokenizer = PreTrainedTokenizerFast(tokenizer_object=backend, **kwargs)
        tokenizer.chat_template = template_raw.decode("utf-8")
    except (ImportError, UnicodeDecodeError, ValueError) as error:
        raise ValueError("exact MedMO tokenizer is unavailable") from error
    return tokenizer


def resolve_prompt_token_counter() -> TokenCounter:
    """Return the exact serving counter, or the conservative fallback.

    This is the sanctioned way for a serving path to obtain a token counter.
    The exact chat-template counter is preferred.  When its hash-pinned
    artifacts are absent, misconfigured, or unloadable, the conservative UTF-8
    upper bound is used instead and the substitution is reported through safe
    logging (no prompt text, no paths, no hashes of student data).

    The fallback is never more permissive than the exact counter: UTF-8 byte
    length is an upper bound on BPE token count, so every budget decision made
    under the fallback is at least as strict as the exact one would have been.
    """
    try:
        counter = load_enabled_medmo_prompt_token_counter()
    except Exception as error:
        log_metric(
            "prompt_tokenizer_fallback",
            stage="prompt_budget",
            outcome="degraded",
            error_class=type(error).__name__,
            counter="conservative_utf8",
        )
        return CONSERVATIVE_TOKEN_COUNTER
    if counter is None:
        log_metric(
            "prompt_tokenizer_fallback",
            stage="prompt_budget",
            outcome="degraded",
            error_code="exact_counter_unavailable",
            counter="conservative_utf8",
        )
        return CONSERVATIVE_TOKEN_COUNTER
    return counter
