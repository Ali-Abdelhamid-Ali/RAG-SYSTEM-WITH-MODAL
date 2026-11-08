"""Anti-repetition sampling settings (plan W3, 2026-11-05)."""

from __future__ import annotations

import asyncio

import pytest

from scr.integrations import raven_chat_service as rcs


def test_nothing_is_sent_when_the_settings_are_unset(monkeypatch):
    for name in ("PRESENCE_PENALTY", "FREQUENCY_PENALTY", "REPETITION_PENALTY", "TOP_P", "TOP_K"):
        monkeypatch.delenv(f"RAVEN_CHAT_ANSWER_{name}", raising=False)
    assert rcs._optional_number("RAVEN_CHAT_ANSWER_PRESENCE_PENALTY", -2.0, 2.0) is None
    assert rcs._optional_integer("RAVEN_CHAT_ANSWER_TOP_K", 1, 1000) is None


def test_set_values_are_read_and_bounded(monkeypatch):
    monkeypatch.setenv("RAVEN_CHAT_ANSWER_PRESENCE_PENALTY", "1.5")
    monkeypatch.setenv("RAVEN_CHAT_ANSWER_TOP_K", "20")
    assert rcs._optional_number("RAVEN_CHAT_ANSWER_PRESENCE_PENALTY", -2.0, 2.0) == 1.5
    assert rcs._optional_integer("RAVEN_CHAT_ANSWER_TOP_K", 1, 1000) == 20
    monkeypatch.setenv("RAVEN_CHAT_ANSWER_PRESENCE_PENALTY", "3")
    with pytest.raises(rcs.ServiceConfigurationError):
        rcs._optional_number("RAVEN_CHAT_ANSWER_PRESENCE_PENALTY", -2.0, 2.0)
    monkeypatch.setenv("RAVEN_CHAT_ANSWER_TOP_K", "0")
    with pytest.raises(rcs.ServiceConfigurationError):
        rcs._optional_integer("RAVEN_CHAT_ANSWER_TOP_K", 1, 1000)


def test_only_the_set_fields_join_the_answer_payload():
    fields = rcs.RavenChatServiceSettings.__dataclass_fields__
    defaults = {name: field.default for name, field in fields.items() if name.startswith("answer_")}
    assert all(defaults[name] is None for name in (
        "answer_presence_penalty", "answer_frequency_penalty", "answer_repetition_penalty", "answer_top_p", "answer_top_k",
    ))
    probe = type("Probe", (), {
        "answer_presence_penalty": 1.5, "answer_frequency_penalty": None, "answer_repetition_penalty": None,
        "answer_top_p": 0.8, "answer_top_k": 20,
    })()
    assert rcs.RavenChatServiceSettings.sampling_extras(probe) == {"presence_penalty": 1.5, "top_p": 0.8, "top_k": 20}


def test_the_client_names_only_guards_the_gpu_server_accepts(monkeypatch) -> None:
    import pytest

    from scr.gpu_modal.query_path_inference.http_server import DECODING_GUARDS as server_guards
    from scr.integrations.raven_chat_service import DECODING_GUARDS, _optional_choice, ServiceConfigurationError

    assert DECODING_GUARDS == server_guards
    monkeypatch.setenv("RAVEN_CHAT_ANSWER_DECODING_GUARD", "raven_no_repeat_ngram_v1")
    assert _optional_choice("RAVEN_CHAT_ANSWER_DECODING_GUARD", DECODING_GUARDS) == "raven_no_repeat_ngram_v1"
    monkeypatch.setenv("RAVEN_CHAT_ANSWER_DECODING_GUARD", "custom")
    with pytest.raises(ServiceConfigurationError):
        _optional_choice("RAVEN_CHAT_ANSWER_DECODING_GUARD", DECODING_GUARDS)


def test_the_retry_profile_replaces_the_answer_sampling_for_its_call_only() -> None:
    from scr.integrations.raven_chat_service import SamplingProfile

    profile = SamplingProfile(name="retry", temperature=0.7, top_p=0.8, top_k=20, repetition_penalty=1.1)
    assert profile.fields() == {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "repetition_penalty": 1.1}
    assert SamplingProfile(name="empty").fields() == {}


# --- plan 2026-11-08 A1 (G1): the study-answer ``min_tokens`` ----------------------

def _min_tokens_settings(**overrides):
    from dataclasses import replace

    settings = rcs.RavenChatServiceSettings(
        site="raven.localhost", service_token="t" * 32, database_url="mysql+pymysql://unused",
        redis_url="redis://unused:6379/0", model_gateway_url="http://gateway.internal:8000",
        model_gateway_api_key="legacy-only-key", cursor_secret="c" * 32,
    )
    return replace(settings, **overrides)


def _capturing_client(settings):
    client = rcs.MedMoHttpChatClient(settings)
    sent: list[dict] = []

    async def completion(*, payload, **_):
        sent.append(dict(payload))
        return rcs.ModelAnswer(text="ok", finish_reason="stop")

    async def stream_completion(*, payload, on_delta, **_):
        sent.append(dict(payload))
        await on_delta("ok")
        return rcs.ModelAnswer(text="ok", finish_reason="stop")

    client._completion = completion
    client._stream_completion = stream_completion
    return client, sent


def test_min_tokens_is_off_by_default_and_bounded(monkeypatch):
    assert rcs.RavenChatServiceSettings.__dataclass_fields__["answer_min_tokens"].default == 0
    _min_tokens_settings(answer_min_tokens=48).validate()
    with pytest.raises(rcs.ServiceConfigurationError, match="RAVEN_CHAT_ANSWER_MIN_TOKENS"):
        _min_tokens_settings(answer_min_tokens=513).validate()
    with pytest.raises(rcs.ServiceConfigurationError, match="RAVEN_CHAT_ANSWER_MIN_TOKENS"):
        _min_tokens_settings(max_new_tokens=48, answer_min_tokens=48).validate()
    with pytest.raises(rcs.ServiceConfigurationError, match="RAVEN_CHAT_ANSWER_MIN_TOKENS"):
        _min_tokens_settings(answer_min_tokens=-1).validate()
    monkeypatch.setenv(rcs.ANSWER_MIN_TOKENS_ENV, "-3")
    with pytest.raises(rcs.ServiceConfigurationError):
        rcs._optional_integer(rcs.ANSWER_MIN_TOKENS_ENV, 0, rcs.MAX_ANSWER_MIN_TOKENS)


def test_min_tokens_is_sent_only_when_passed_and_never_as_a_sampling_extra():
    asyncio.run(_test_min_tokens_is_sent_only_when_passed_and_never_as_a_sampling_extra())


async def _test_min_tokens_is_sent_only_when_passed_and_never_as_a_sampling_extra():
    settings = _min_tokens_settings(answer_min_tokens=48)
    assert "min_tokens" not in settings.sampling_extras()
    client, sent = _capturing_client(settings)
    messages = [rcs.ChatMessage(role="user", content="List the extraocular muscles.")]
    await client.generate_with_telemetry(user_id="u", chat_id=None, messages=messages, invocation=None)
    await client.generate_with_telemetry(user_id="u", chat_id=None, messages=messages, invocation=None, min_tokens=48)
    await client.generate_with_telemetry(
        user_id="u", chat_id=None, messages=messages, invocation=None, min_tokens=48, on_delta=_noop,
    )
    assert "min_tokens" not in sent[0]
    assert sent[1]["min_tokens"] == 48 and sent[2]["min_tokens"] == 48 and sent[2]["stream"] is True


def test_the_turn_analysis_call_never_carries_min_tokens():
    asyncio.run(_test_the_turn_analysis_call_never_carries_min_tokens())


async def _test_the_turn_analysis_call_never_carries_min_tokens():
    from scr.shared.prompts import turn as turn_prompts

    client, sent = _capturing_client(_min_tokens_settings(answer_min_tokens=48))
    await client.complete_turn_analysis(
        messages=[rcs.ChatMessage(role="user", content="hi")], max_tokens=64,
        response_format=turn_prompts.response_format(), timeout_seconds=5,
    )
    assert "min_tokens" not in sent[0]


def test_min_tokens_reaches_the_stream_through_the_langchain_adapter():
    asyncio.run(_test_min_tokens_reaches_the_stream_through_the_langchain_adapter())


async def _test_min_tokens_reaches_the_stream_through_the_langchain_adapter():
    from scr.stores.llm.medmo_chat_model import MedMoChatModel

    seen: list[dict] = []

    class _Client:
        _settings = _min_tokens_settings()

        async def generate_with_telemetry(self, **kwargs):
            seen.append(kwargs)
            await kwargs["on_delta"]("ok")
            return rcs.ModelAnswer(text="ok", finish_reason="stop")

    from langchain_core.messages import HumanMessage

    model = MedMoChatModel(client=_Client(), user_id="u", chat_id=None, invocation=None, min_tokens=48)
    chunks = [chunk async for chunk in model.astream([HumanMessage(content="q")])]
    assert chunks and seen[0]["min_tokens"] == 48
    plain = MedMoChatModel(client=_Client(), user_id="u", chat_id=None, invocation=None)
    _ = [chunk async for chunk in plain.astream([HumanMessage(content="q")])]
    assert "min_tokens" not in seen[1]


async def _noop(_text: str) -> None:
    return None
