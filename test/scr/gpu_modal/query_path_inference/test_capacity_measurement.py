"""Plan 2026-11-24, Part 6: the pieces a GPU capacity experiment needs.

* the experiment runs on its own Modal app, held to one container;
* each non-streamed chat's token counts reach its ``gpu_request`` line;
* SGLang's prefix-cache report is a setting, off unless asked for.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from scr.gpu_modal.query_path_inference import http_server
from scr.gpu_modal.query_path_inference.config import (
    EXPERIMENT_MODAL_APP_NAME,
    LIVE_MODAL_APP_NAME,
    QueryPathSettings,
)
from scr.gpu_modal.query_path_inference.providers import GpuRequestTelemetry, gpu_request_scope
from scr.gpu_modal.query_path_inference.runtime import QueryModelPaths, QueryRuntime
from scr.gpu_modal.shared import json_log


def test_the_live_app_name_is_the_default() -> None:
    assert QueryPathSettings().modal_app_name == LIVE_MODAL_APP_NAME == "rag-query-path-inference"


def test_the_experiment_app_name_is_read_from_the_environment() -> None:
    settings = QueryPathSettings.from_env({"RAG_QUERY_MODAL_APP_NAME": EXPERIMENT_MODAL_APP_NAME})
    assert settings.modal_app_name == "rag-query-path-inference-exp"


def test_any_other_app_name_is_refused() -> None:
    with pytest.raises((ValidationError, ValueError)):
        QueryPathSettings.from_env({"RAG_QUERY_MODAL_APP_NAME": "someone-elses-app"})


def test_the_experiment_app_is_held_to_one_container() -> None:
    with pytest.raises((ValidationError, ValueError), match="one container"):
        QueryPathSettings(modal_app_name=EXPERIMENT_MODAL_APP_NAME, max_containers=2)
    assert QueryPathSettings(modal_app_name=EXPERIMENT_MODAL_APP_NAME, max_containers=1).max_containers == 1


def _record(content: bytes) -> GpuRequestTelemetry:
    telemetry = GpuRequestTelemetry()
    with gpu_request_scope(telemetry, request_id=None, trace_id=None):
        http_server._record_usage(content)
    return telemetry


def test_usage_counts_are_copied_onto_the_request_line() -> None:
    body = {"choices": [], "usage": {"prompt_tokens": 2210, "completion_tokens": 91,
                                     "prompt_tokens_details": {"cached_tokens": 640}}}
    telemetry = _record(json.dumps(body).encode())
    assert (telemetry.prompt_tokens, telemetry.completion_tokens, telemetry.cached_tokens) == (2210, 91, 640)


@pytest.mark.parametrize("content", [
    b"not json",
    b"[]",
    json.dumps({"usage": None}).encode(),
    json.dumps({"usage": {"prompt_tokens": "2210", "completion_tokens": -1, "prompt_tokens_details": None}}).encode(),
    json.dumps({"usage": {"prompt_tokens": True}}).encode(),
])
def test_a_body_without_valid_counts_records_nothing(content: bytes) -> None:
    telemetry = _record(content)
    assert (telemetry.prompt_tokens, telemetry.completion_tokens, telemetry.cached_tokens) == (None, None, None)


def test_outside_a_request_scope_nothing_happens() -> None:
    http_server._record_usage(json.dumps({"usage": {"prompt_tokens": 1}}).encode())  # must not raise


def test_the_token_counts_are_allowed_on_the_safe_log_line() -> None:
    for name in ("prompt_tokens", "completion_tokens", "cached_tokens"):
        assert name in json_log._INTEGER_FIELDS


def _runtime(settings: QueryPathSettings, tmp_path: Path) -> QueryRuntime:
    paths = QueryModelPaths(
        medmo_model=tmp_path / "medmo", embedding_model=tmp_path / "embedding", reranker_model=tmp_path / "reranker",
        embedding_metadata=tmp_path / "embedding.metadata", reranker_metadata=tmp_path / "reranker.metadata",
        contract_manifest=Path("scr/gpu_modal/query_path_inference/model_contract.json"),
    )
    return QueryRuntime(settings=settings, paths=paths, port=8000)


def test_the_cache_report_flag_is_off_by_default(tmp_path: Path) -> None:
    assert "--enable-cache-report" not in _runtime(QueryPathSettings(), tmp_path).sglang_command()


def test_the_cache_report_flag_follows_its_setting(tmp_path: Path) -> None:
    settings = QueryPathSettings.from_env({"RAG_QUERY_SGLANG_ENABLE_CACHE_REPORT": "true"})
    assert "--enable-cache-report" in _runtime(settings, tmp_path).sglang_command()
