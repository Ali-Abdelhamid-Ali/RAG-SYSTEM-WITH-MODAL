"""Direct inference boundary contract tests."""

from __future__ import annotations

import inspect

import pytest

from scr.helper import MEDMO_DEFAULT_MAX_NEW_TOKENS
from scr.stores.llm.LLMInterface import LLMInterface


def test_llm_interface_cannot_be_used_without_a_direct_prediction_implementation() -> None:
    with pytest.raises(TypeError):
        LLMInterface()


def test_llm_interface_prediction_contract_accepts_text_or_image_without_retrieval_parameters() -> None:
    parameters = inspect.signature(LLMInterface.predict).parameters

    assert list(parameters) == ["self", "text", "image_bytes", "image_filename", "max_new_tokens"]
    assert parameters["text"].default is None
    assert parameters["image_bytes"].default is None
    assert parameters["image_filename"].default is None
    assert parameters["max_new_tokens"].default == MEDMO_DEFAULT_MAX_NEW_TOKENS
