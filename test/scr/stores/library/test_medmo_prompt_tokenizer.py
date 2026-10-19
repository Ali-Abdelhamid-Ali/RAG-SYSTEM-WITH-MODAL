from __future__ import annotations

from hashlib import sha256
import json

import pytest
from tokenizers import Tokenizer
from tokenizers.models import WordLevel
from tokenizers.pre_tokenizers import Whitespace

from scr.stores.library.medmo_prompt_tokenizer import (
    MEDMO_PROMPT_TOKENIZER_REVISION,
    load_enabled_medmo_prompt_token_counter,
)
from scr.stores.library.retrieval_context import ConservativeUtf8TokenCounter, _prompt_tokens


def _configure_pinned_artifacts(monkeypatch, tmp_path):
    tokenizer = Tokenizer(WordLevel({"[UNK]": 0, "system": 1, "user": 2, "assistant": 3, "hello": 4, "<eos>": 5}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = Whitespace()
    tokenizer.enable_truncation(max_length=2)
    tokenizer_path = tmp_path / "tokenizer.json"
    tokenizer.save(str(tokenizer_path))
    config_path = tmp_path / "tokenizer_config.json"
    config_path.write_text(json.dumps({
        "tokenizer_class": "Qwen2Tokenizer", "eos_token": "<eos>", "pad_token": "[UNK]",
        "additional_special_tokens": ["<eos>"], "add_bos_token": False,
    }), encoding="utf-8")
    template_path = tmp_path / "chat_template.jinja"
    template_path.write_text(
        "{% for message in messages %}{{ message['role'] }}:{{ message['content'] }}\\n{% endfor %}"
        "{% if add_generation_prompt %}assistant:{% endif %}",
        encoding="utf-8",
    )
    monkeypatch.setenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_REVISION", MEDMO_PROMPT_TOKENIZER_REVISION)
    for name, path in {
        "TOKENIZER": tokenizer_path, "TOKENIZER_CONFIG": config_path, "CHAT_TEMPLATE": template_path,
    }.items():
        monkeypatch.setenv(f"RAVEN_LIBRARY_EXACT_MEDMO_{name}_PATH", str(path))
        monkeypatch.setenv(
            f"RAVEN_LIBRARY_EXACT_MEDMO_{name}_SHA256", sha256(path.read_bytes()).hexdigest()
        )
    return tokenizer_path


def test_exact_medmo_counter_is_opt_in_and_uses_the_pinned_chat_template(monkeypatch, tmp_path) -> None:
    assert load_enabled_medmo_prompt_token_counter() is None
    _configure_pinned_artifacts(monkeypatch, tmp_path)

    counter = load_enabled_medmo_prompt_token_counter()
    assert counter is not None
    messages = (("system", "hello"), ("user", "hello"))
    # This is the tokenizer's rendered Jinja envelope, including the assistant
    # generation marker, not JSON serialization plus a guessed reserve.
    exact = counter.count_messages(messages)
    assert exact == _prompt_tokens(messages, counter, template_overhead_tokens=999)
    # Raw tokenizing a hand-rendered string misses tokenizer/template behavior
    # (including special-token handling), so it is not an exact substitute.
    assert exact != counter.count("system:hello\nuser:hello\nassistant:")
    assert counter._tokenizer.eos_token == "<eos>"
    # The persisted max-length setting in the fixture was two; it must not
    # truncate a budgeting count.
    assert counter.count("hello hello hello hello") == 4
    assert exact != _prompt_tokens(messages, ConservativeUtf8TokenCounter(), template_overhead_tokens=128)


def test_exact_medmo_counter_refuses_tampered_or_unpinned_artifacts(monkeypatch, tmp_path) -> None:
    tokenizer_path = _configure_pinned_artifacts(monkeypatch, tmp_path)
    monkeypatch.setenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_SHA256", "0" * 64)
    with pytest.raises(ValueError, match="hash mismatch"):
        load_enabled_medmo_prompt_token_counter()

    monkeypatch.setenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_SHA256", sha256(tokenizer_path.read_bytes()).hexdigest())
    monkeypatch.setenv("RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_REVISION", "unreviewed")
    with pytest.raises(ValueError, match="revision"):
        load_enabled_medmo_prompt_token_counter()


def test_exact_medmo_counter_constructs_from_verified_bytes_not_reopened_path(monkeypatch, tmp_path) -> None:
    import scr.stores.library.medmo_prompt_tokenizer as prompt_tokenizer

    tokenizer_path = _configure_pinned_artifacts(monkeypatch, tmp_path)
    original = prompt_tokenizer._build_verified_fast_tokenizer

    def replace_path_after_verified_read(**kwargs):
        tokenizer_path.write_text("not a tokenizer", encoding="utf-8")
        return original(**kwargs)

    monkeypatch.setattr(prompt_tokenizer, "_build_verified_fast_tokenizer", replace_path_after_verified_read)
    counter = load_enabled_medmo_prompt_token_counter()
    assert counter is not None
    assert counter.count("hello") == 1
