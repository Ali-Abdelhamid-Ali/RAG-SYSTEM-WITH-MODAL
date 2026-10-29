"""``scr/model_gateway_settings.py``: one reader for the gateway URL and model name (WS5)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scr.model_gateway_settings import (
    DEFAULT_SERVED_MODEL_NAME,
    MODEL_GATEWAY_URL_VARIABLE,
    SERVED_MODEL_NAME_VARIABLE,
    ModelGatewaySettings,
)

ROOT = Path(__file__).resolve().parents[2]


def test_unset_variables_give_an_empty_url_and_the_default_model() -> None:
    assert ModelGatewaySettings.from_environment({}) == ModelGatewaySettings(
        url="", served_model_name=DEFAULT_SERVED_MODEL_NAME
    )
    assert DEFAULT_SERVED_MODEL_NAME == "medmo-8b-fp8"


def test_values_are_normalised_exactly_as_the_callers_did_before() -> None:
    settings = ModelGatewaySettings.from_environment(
        {MODEL_GATEWAY_URL_VARIABLE: "  http://gateway:8000/ ", SERVED_MODEL_NAME_VARIABLE: " medmo-x "}
    )
    assert settings == ModelGatewaySettings(url="http://gateway:8000", served_model_name="medmo-x")
    # A blank model name stays blank, so every caller's "is required" refusal fires.
    assert ModelGatewaySettings.from_environment({SERVED_MODEL_NAME_VARIABLE: "  "}).served_model_name == ""


def test_the_process_environment_is_the_default_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MODEL_GATEWAY_URL_VARIABLE, "https://gw.example/")
    monkeypatch.delenv(SERVED_MODEL_NAME_VARIABLE, raising=False)
    assert ModelGatewaySettings.from_environment().url == "https://gw.example"


@pytest.mark.parametrize(
    "relative",
    [
        "scr/stores/embeddings/providers/ModalBGEEmbeddingProvider.py",
        "scr/stores/embeddings/providers/ModalBGEHybridEmbeddingProvider.py",
        "scr/stores/rerankers/providers/modal_bge_reranker.py",
        "scr/stores/library/query_rewriter.py",
        "scr/integrations/raven_chat_service.py",
    ],
)
def test_no_model_caller_reads_the_two_variables_or_retypes_the_default(relative: str) -> None:
    source = (ROOT / relative).read_text(encoding="utf-8")
    literals = {
        node.value for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert not literals & {MODEL_GATEWAY_URL_VARIABLE, SERVED_MODEL_NAME_VARIABLE}, relative


def test_the_chat_settings_default_model_is_the_shared_constant() -> None:
    from scr.integrations.raven_chat_service import RavenChatServiceSettings

    assert RavenChatServiceSettings.__dataclass_fields__["medmo_model"].default == DEFAULT_SERVED_MODEL_NAME
    source = (ROOT / "scr/integrations/raven_chat_service.py").read_text(encoding="utf-8")
    assert f'"{DEFAULT_SERVED_MODEL_NAME}"' not in source
