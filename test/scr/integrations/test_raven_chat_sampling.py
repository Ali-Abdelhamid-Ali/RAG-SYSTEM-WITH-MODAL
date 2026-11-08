"""Anti-repetition sampling settings (plan W3, 2026-11-05)."""

from __future__ import annotations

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
