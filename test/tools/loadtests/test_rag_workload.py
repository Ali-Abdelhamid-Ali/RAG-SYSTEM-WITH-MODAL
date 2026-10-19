"""Request shapes follow the repository's evidence; decisions have no defaults."""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from tools.loadtests import rag_workload as workload

ROOT = Path(__file__).resolve().parents[3]


def _questions_file(tmp_path: Path) -> Path:
    path = tmp_path / "questions.json"
    path.write_text(json.dumps({"questions": [{"prompt": "What does glaucoma damage?"}, {"prompt": "  "}, {"x": 1}]}))
    return path


def test_the_question_pool_keeps_only_non_empty_prompts(tmp_path: Path) -> None:
    assert workload.load_question_pool(_questions_file(tmp_path)) == ("What does glaucoma damage?",)
    empty = tmp_path / "empty.json"
    empty.write_text(json.dumps({"questions": []}))
    with pytest.raises(ValueError):
        workload.load_question_pool(empty)


def test_the_default_fixture_is_the_evaluation_question_set_when_present() -> None:
    if not workload.DEFAULT_QUESTION_FILE.exists():
        pytest.skip("evaluation fixture not present in this checkout")
    pool = workload.load_question_pool()
    assert len(pool) == 30
    assert all(25 <= len(question.encode("utf-8")) <= 109 for question in pool)


def test_filler_text_has_exactly_the_requested_byte_length_and_is_deterministic() -> None:
    for size in (0, 1, 600, 2058, 7552):
        text = workload.filler_text(random.Random(1), size)
        assert len(text.encode("utf-8")) == size
    assert workload.filler_text(random.Random(7), 900) == workload.filler_text(random.Random(7), 900)


def test_sources_respect_keep_five_and_the_byte_budget() -> None:
    rng = random.Random(3)
    for _ in range(500):
        sources = workload.assemble_sources(rng)
        assert 1 <= len(sources) <= workload.RERANK_KEEP
        assert sum(len(text.encode("utf-8")) for text in sources) <= workload.CONTEXT_BYTE_BUDGET
        assert all(workload.CHUNK_BYTES_MIN <= len(text) <= workload.CHUNK_BYTES_MAX for text in sources)


def test_the_chat_body_is_a_streamed_512_token_request_with_usage_requested() -> None:
    body = workload.build_chat_body(random.Random(1), "Q?", profile="evidence")
    assert body["model"] == workload.CHAT_MODEL
    assert body["stream"] is True
    assert body["max_tokens"] == workload.MAX_ANSWER_TOKENS == 512
    assert body["stream_options"] == {"include_usage": True}
    assert body["messages"][0]["role"] == "system"
    assert body["messages"][-1]["content"].endswith("Question: Q?")


def test_the_ceiling_profile_prompt_never_exceeds_the_prompt_ceiling_in_bytes() -> None:
    body = workload.build_chat_body(random.Random(1), "Q?" * 20, profile="ceiling")
    total = sum(len(message["content"].encode("utf-8")) for message in body["messages"])
    # Bytes are an upper bound on tokens (scr/prompt_budget.py), so this fits.
    assert total <= workload.PROMPT_CEILING_TOKENS
    with pytest.raises(ValueError):
        workload.build_chat_body(random.Random(1), "Q?", profile="huge")


def test_history_is_bounded_by_the_code_defaults() -> None:
    messages = workload.history_messages(random.Random(1), workload.HISTORY_MESSAGE_LIMIT)
    assert len(messages) == 20
    assert sum(len(message["content"]) for message in messages) <= workload.HISTORY_CHAR_BUDGET
    with pytest.raises(ValueError):
        workload.history_messages(random.Random(1), 21)


def test_rerank_and_ingestion_bodies_use_the_configured_window_and_batch() -> None:
    rerank = workload.build_rerank_body(random.Random(1), "Q?")
    assert rerank["model"] == workload.RERANKER_MODEL and len(rerank["documents"]) == 50
    ingest = workload.build_ingestion_body(random.Random(1), hybrid=False)
    assert ingest["model"] == workload.EMBEDDING_MODEL and len(ingest["input"]) == 16
    assert workload.build_ingestion_body(random.Random(1), hybrid=True)["model"] == workload.HYBRID_EMBEDDING_MODEL


def test_the_gateway_contract_names_match_the_gateway_itself() -> None:
    """Oracle: the gateway's own constants, so the scripts cannot drift from it."""

    from scr.gpu_modal.gateway import app as gateway_app
    from scr.gpu_modal.gateway import config as gateway_config

    assert workload.CHAT_MODEL == gateway_app.MEDMO_MODEL
    assert workload.EMBEDDING_MODEL == gateway_app.EMBEDDING_MODEL
    assert workload.RERANKER_MODEL == gateway_app.RERANKER_MODEL
    assert workload.HYBRID_EMBEDDING_MODEL == gateway_app.HYBRID_EMBEDDING_MODEL
    assert workload.DISPATCH_STATE_HEADER == gateway_app.DISPATCH_STATE_HEADER
    assert workload.FALLBACK_HEADER == gateway_app.FALLBACK_HEADER
    assert workload.PRIORITY_HEADER == gateway_config.PRIORITY_HEADER
    assert set(gateway_app.PATH_ROUTE) == {
        workload.CHAT_PATH, workload.EMBEDDINGS_PATH, workload.RERANK_PATH, workload.HYBRID_EMBEDDINGS_PATH,
    }


def test_content_detection_matches_the_gateway_meter() -> None:
    from scr.gpu_modal.gateway import telemetry

    events = [
        {"choices": [{"delta": {"content": "a"}}]},
        {"choices": [{"delta": {"reasoning_content": "r"}}]},
        {"choices": [{"delta": {"content": ""}}]},
        {"choices": [{"text": "t"}]},
        {"choices": []},
        {"usage": {"prompt_tokens": 3}},
    ]
    assert [workload.has_content(event) for event in events] == [telemetry._has_content(event) for event in events]


def test_sse_lines_parse_only_json_data_events() -> None:
    assert workload.parse_sse_data_line(b'data: {"a": 1}') == {"a": 1}
    assert workload.parse_sse_data_line("data: [DONE]") is None
    assert workload.parse_sse_data_line(": keepalive") is None
    assert workload.parse_sse_data_line("data: not json") is None


def test_responses_are_classified_by_the_dispatch_marker() -> None:
    marker = {"x-rag-dispatch-state": "not-dispatched"}
    assert workload.classify_response(200, {}) == "ok"
    assert workload.classify_response(429, marker) == "refused_not_dispatched"
    assert workload.classify_response(503, {"X-RAG-Dispatch-State": "not-dispatched"}) == "refused_not_dispatched"
    assert workload.classify_response(503, {}) == "upstream_error"
    assert workload.classify_response(502, marker) == "upstream_error"
    assert workload.classify_response(400, {}) == "client_error"


def test_think_time_has_no_default_and_the_sampler_has_the_requested_mean() -> None:
    with pytest.raises(ValueError):
        workload.think_time_sampler(0, random.Random(1))
    sample = workload.think_time_sampler(30.0, random.Random(1))
    values = [sample() for _ in range(20_000)]
    assert all(value >= 0 for value in values)
    assert sum(values) / len(values) == pytest.approx(30.0, rel=0.05)


BASE = {"RAG_LOADTEST_THINK_TIME_SECONDS": "60", "RAG_LOADTEST_USERS": "4", "RAG_LOADTEST_SPAWN_RATE": "1"}


@pytest.mark.parametrize("scenario", workload.SCENARIOS)
def test_every_scenario_refuses_an_empty_environment_and_names_its_decisions(scenario: str) -> None:
    with pytest.raises(workload.ScenarioError) as raised:
        workload.scenario_from_environment(scenario, {})
    assert "RAG_LOADTEST_THINK_TIME_SECONDS" in str(raised.value)


def test_steady_holds_one_stage() -> None:
    config = workload.scenario_from_environment("steady", BASE)
    assert config.peak_users == 4 and config.phase_at(10_000) == "baseline"


def test_spike_has_baseline_spike_and_after_stages() -> None:
    environ = {
        "RAG_LOADTEST_THINK_TIME_SECONDS": "60", "RAG_LOADTEST_BASE_USERS": "2", "RAG_LOADTEST_SPAWN_RATE": "1",
        "RAG_LOADTEST_SPIKE_USERS": "10", "RAG_LOADTEST_SPIKE_AT_SECONDS": "100",
        "RAG_LOADTEST_SPIKE_WINDOW_SECONDS": "20", "RAG_LOADTEST_SPIKE_HOLD_SECONDS": "60",
    }
    config = workload.scenario_from_environment("spike", environ)
    assert [config.phase_at(t) for t in (0, 100, 179, 180)] == ["baseline", "spike", "spike", "after"]
    assert config.stage_at(100).spawn_rate == pytest.approx(8 / 20)
    with pytest.raises(workload.ScenarioError):
        workload.scenario_from_environment("spike", {**environ, "RAG_LOADTEST_SPIKE_USERS": "2"})


def test_ingestion_burst_requires_an_explicit_priority_choice() -> None:
    environ = {
        **BASE, "RAG_LOADTEST_INGESTION_USERS": "2", "RAG_LOADTEST_INGESTION_AT_SECONDS": "60",
        "RAG_LOADTEST_INGESTION_DURATION_SECONDS": "120",
    }
    with pytest.raises(workload.ScenarioError) as raised:
        workload.scenario_from_environment("ingestion_burst", environ)
    assert "RAG_LOADTEST_INGESTION_PRIORITY" in str(raised.value)
    config = workload.scenario_from_environment("ingestion_burst", {**environ, "RAG_LOADTEST_INGESTION_PRIORITY": "absent"})
    assert config.ingestion_users == 2 and config.peak_users == 6
    assert config.ingestion_window == (60.0, 180.0)
    assert [config.phase_at(t) for t in (0, 60, 180)] == ["baseline", "burst", "after"]


def test_gpu_kill_only_instructs_the_operator() -> None:
    environ = {**BASE, "RAG_LOADTEST_KILL_AT_SECONDS": "120", "RAG_LOADTEST_RESTORE_AT_SECONDS": "300"}
    config = workload.scenario_from_environment("gpu_kill", environ)
    assert [config.phase_at(t) for t in (0, 120, 300)] == ["baseline", "killed", "restored"]
    assert [text.split()[0] for _, text in config.operator_events] == ["stop", "restore"]
    with pytest.raises(workload.ScenarioError):
        workload.scenario_from_environment("gpu_kill", {**environ, "RAG_LOADTEST_RESTORE_AT_SECONDS": "100"})


def test_slo_verdicts_need_a_user_chosen_target() -> None:
    assert "DECISION REQUIRED" in workload.slo_verdict(1.0, "RAG_LOADTEST_SLO_TTFT_P95_SECONDS", {})
    assert workload.slo_verdict(1.0, "T", {"T": "2"}) == "PASS"
    assert workload.slo_verdict(3.0, "T", {"T": "2"}) == "FAIL"
    assert "nothing observed" in workload.slo_verdict(None, "T", {"T": "2"})


def test_nearest_rank_percentile() -> None:
    assert workload.percentile([], 95) is None
    assert workload.percentile([3, 1, 2], 50) == 2
    assert workload.percentile(list(range(1, 101)), 99) == 99
