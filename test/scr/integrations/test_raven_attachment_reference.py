"""The yes/no attachment-reference question (2026-11-10): runner, client and dispatcher.

Production 843f604: "the image I sent" got an invented diagnosis because the
turn analysis's flag read false (it caught 29 of 72 new phrasings). The
separate question, scored by its first token's logprobs, decides instead.
"""

from __future__ import annotations

import asyncio
import json
import math
from types import SimpleNamespace

import httpx
import pytest

from scr.integrations.raven_attachment_reference import AttachmentReferenceOutcome, run_attachment_reference
from scr.integrations.raven_chat_service import ChatMessage, MedMoHttpChatClient, ModelAnswer, _first_token_top_logprobs
from scr.integrations.raven_job_service import _study_answer_min_tokens, _turn_calls_need_ready_model
from scr.shared.prompts import attachment
from scr.shared.prompts import style as style_prompts
from scr.shared.prompts.settings import TurnAnalysisSettings
from test.scr.integrations.test_raven_chat_service import _chat_settings
from test.scr.integrations.test_raven_job_service import _run_m53_library_answer

YES = (("yes", math.log(0.9)), ("no", math.log(0.1)))
NO = (("yes", math.log(0.1)), ("no", math.log(0.9)))


def _turn(*, turn_type="study_question", attachment_flag=False) -> str:
    return json.dumps({"turn_type": turn_type, "refers_to_attachment": attachment_flag,
                       "refers_to_selected_material": False})


def _run(coroutine):
    return asyncio.run(coroutine)


# --- the runner ---------------------------------------------------------------

def test_a_scored_answer_returns_the_probability_of_yes():
    calls = []

    async def complete(**kwargs):
        calls.append(kwargs)
        return ModelAnswer(text="yes", first_token_top_logprobs=YES)

    outcome = _run(run_attachment_reference(
        SimpleNamespace(complete_attachment_reference=complete), question="الصورة اللي بعتها فيها ايه",
        message_factory=ChatMessage, top_logprobs=10, timeout_seconds=5,
    ))
    assert outcome.status == "scored" and outcome.probability == pytest.approx(0.9)
    assert outcome.refers(0.75) and not outcome.refers(0.95)
    [call] = calls
    assert call["top_logprobs"] == 10
    [message] = call["messages"]
    assert message.role == "user" and message.content == attachment.user_message("الصورة اللي بعتها فيها ايه")


def test_a_client_without_the_call_is_unsupported():
    outcome = _run(run_attachment_reference(object(), question="q", message_factory=ChatMessage,
                                            top_logprobs=10, timeout_seconds=5))
    assert outcome == AttachmentReferenceOutcome(status="unsupported") and not outcome.refers(0.5)


def test_a_failed_slow_or_unscored_call_never_fails_the_turn():
    async def broken(**_kwargs):
        raise RuntimeError("down")

    async def slow(**_kwargs):
        await asyncio.sleep(5)

    async def unscored(**_kwargs):
        return ModelAnswer(text="maybe")

    for complete, status in ((broken, "failed"), (slow, "timeout"), (unscored, "unscored")):
        outcome = _run(run_attachment_reference(
            SimpleNamespace(complete_attachment_reference=complete), question="q",
            message_factory=ChatMessage, top_logprobs=10, timeout_seconds=1,
        ))
        assert outcome.status == status and outcome.probability is None and not outcome.refers(0.01)


def test_cancellation_still_propagates():
    async def cancelled(**_kwargs):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        _run(run_attachment_reference(SimpleNamespace(complete_attachment_reference=cancelled), question="q",
                                      message_factory=ChatMessage, top_logprobs=10, timeout_seconds=1))


# --- the client ---------------------------------------------------------------

def test_the_first_token_alternatives_are_read_bounded_and_checked():
    decoded = {"choices": [{"logprobs": {"content": [{"top_logprobs": [
        {"token": "yes", "logprob": -0.1}, {"token": "no", "logprob": -2.5},
        {"token": "x" * 65, "logprob": -1.0}, {"token": "bad", "logprob": 0.5},
        {"token": "nan", "logprob": float("nan")}, {"token": 3, "logprob": -1.0}, "junk",
    ]}]}}]}
    assert _first_token_top_logprobs(decoded) == (("yes", -0.1), ("no", -2.5))
    assert _first_token_top_logprobs({"choices": [{"message": {"content": "yes"}}]}) == ()
    many = {"choices": [{"logprobs": {"content": [{"top_logprobs": [{"token": f"t{i}", "logprob": -1.0} for i in range(40)]}]}}]}
    assert len(_first_token_top_logprobs(many)) == 20


def _signed_auth():
    from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose

    key = ServiceKey(key_id="api-gateway-a", purpose=ServicePurpose.GATEWAY, site="raven.localhost", secret=b"g" * 32)
    return ServiceAuthSettings(mode="signed", environment="isolated", authority="api.internal:8080", keys=(key,),
                               replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True)


def test_the_call_asks_for_one_token_and_its_alternatives():
    from scr.gpu_modal.query_path_inference.http_server import _validate_chat_payload

    auth = _signed_auth()
    sent = []

    async def handler(request):
        payload = json.loads(request.content)
        sent.append(payload)
        # The GPU server accepts the payload as it is (no allowlist change needed).
        await _validate_chat_payload(dict(payload), max_new_tokens=512)
        return httpx.Response(200, json={"choices": [{
            "message": {"content": "yes"}, "finish_reason": "length",
            "logprobs": {"content": [{"token": "yes", "logprob": -0.2,
                                      "top_logprobs": [{"token": "yes", "logprob": -0.2}, {"token": "no", "logprob": -1.8}]}]},
        }]})

    async def scenario():
        client = MedMoHttpChatClient(_chat_settings(), service_auth_settings=auth,
                                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        try:
            return await client.complete_attachment_reference(
                messages=[ChatMessage(role="user", content=attachment.user_message("my X-ray"))],
                top_logprobs=10, timeout_seconds=5,
            )
        finally:
            await client.close()

    answer = _run(scenario())
    [payload] = sent
    assert payload["max_tokens"] == 1 and payload["logprobs"] is True and payload["top_logprobs"] == 10
    assert "response_format" not in payload and "min_tokens" not in payload
    assert answer.first_token_top_logprobs == (("yes", -0.2), ("no", -1.8))
    assert attachment.yes_probability(answer.first_token_top_logprobs) > 0.8


def test_other_calls_carry_no_alternatives():
    async def handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "an answer"}, "finish_reason": "stop",
            "logprobs": {"content": [{"top_logprobs": [{"token": "an", "logprob": -0.1}]}]}}]})

    async def scenario():
        client = MedMoHttpChatClient(_chat_settings(), service_auth_settings=_signed_auth(),
                                     http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        try:
            return await client._completion(payload={"model": "m", "messages": [], "max_tokens": 8},
                                            timeout_seconds=5, invocation=None, maximum_bytes=1000)
        finally:
            await client.close()

    assert _run(scenario()).first_token_top_logprobs == ()


# --- the dispatcher -----------------------------------------------------------

def _last_user(run) -> str:
    return run.generated[0]["messages"][-1].content


def test_the_question_decides_when_the_analysis_flag_misses(monkeypatch):
    """Production 39a79780: the flag read false and "Stroke" was diagnosed."""

    run = _run_m53_library_answer(monkeypatch, question="ايه التشخيص من الصورة اللي بعتها؟", raw="مفيش صورة وصلت.",
                                  mode="general", turn=_turn(), attachment_logprobs=YES, answer_min_tokens=48)
    assert len(run.attachment_calls) == 1
    assert style_prompts.MISSING_ATTACHMENT_FACT in _last_user(run)
    # A one-sentence reply: the study floor would push it on into an echo.
    assert "min_tokens" not in run.generated[0]


def test_a_low_score_leaves_an_ordinary_question_alone(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="ما وظيفة القرنية؟", raw="القرنية تكسر الضوء.",
                                  mode="general", turn=_turn(), attachment_logprobs=NO, answer_min_tokens=48)
    assert len(run.attachment_calls) == 1
    assert style_prompts.MISSING_ATTACHMENT_FACT not in _last_user(run)
    assert run.generated[0]["min_tokens"] == 48


def test_no_extra_call_when_the_analysis_already_says_so(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="Is the scan I sent normal?", raw="It did not arrive.",
                                  mode="general", turn=_turn(attachment_flag=True), attachment_logprobs=NO)
    assert run.attachment_calls == []
    assert style_prompts.MISSING_ATTACHMENT_FACT in _last_user(run)


def test_no_call_for_a_social_message(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="شكرا", raw="العفو", mode="general",
                                  turn=_turn(turn_type="social"), attachment_logprobs=YES)
    assert run.attachment_calls == []


def test_off_means_no_call_and_the_flag_alone(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="الصورة اللي بعتها فيها ايه", raw="...", mode="general",
                                  turn=_turn(), attachment_logprobs=YES,
                                  turn_analysis=TurnAnalysisSettings(attachment_reference_enabled=False))
    assert run.attachment_calls == []
    assert style_prompts.MISSING_ATTACHMENT_FACT not in _last_user(run)


def test_the_threshold_is_the_setting(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="الصورة اللي بعتها فيها ايه", raw="...", mode="general",
                                  turn=_turn(), attachment_logprobs=YES,
                                  turn_analysis=TurnAnalysisSettings(attachment_reference_threshold=0.95))
    assert len(run.attachment_calls) == 1
    assert style_prompts.MISSING_ATTACHMENT_FACT not in _last_user(run)


def test_an_image_question_never_asks(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="Describe this image.", raw="A fundus photograph.",
                                  mode="image", turn=_turn(), attachment_logprobs=YES)
    assert run.attachment_calls == []


def test_the_study_floor_is_not_sent_to_a_missing_attachment_reply():
    arguments = dict(configured=48, turn_route="answer", turn_type="study_question", has_image=False, structured=False)
    assert _study_answer_min_tokens(**arguments) == 48
    assert _study_answer_min_tokens(**arguments, missing_attachment=True) is None


def test_a_turn_that_asks_the_model_first_waits_for_a_ready_model():
    """api_flow 83: no model call while the GPU sleeps -- the question included."""

    from scr.shared.prompts.turn import TurnFacts

    text = TurnFacts(images_attached=0, files_attached=0, material="none")
    image = TurnFacts(images_attached=1, files_attached=0, material="none")
    both = SimpleNamespace(complete_turn_analysis=lambda **_: None, complete_attachment_reference=lambda **_: None)
    only_question = SimpleNamespace(complete_attachment_reference=lambda **_: None)
    analysis_off = TurnAnalysisSettings(enabled=False)
    assert _turn_calls_need_ready_model(TurnAnalysisSettings(), both, text)
    assert _turn_calls_need_ready_model(analysis_off, only_question, text)
    assert not _turn_calls_need_ready_model(TurnAnalysisSettings(), both, image)
    assert not _turn_calls_need_ready_model(
        TurnAnalysisSettings(enabled=False, attachment_reference_enabled=False), both, text)
    assert not _turn_calls_need_ready_model(analysis_off, object(), text)


def test_a_question_about_the_chosen_material_never_reads_as_a_missing_attachment(monkeypatch):
    """Harness² round 0 (2026-11-10): "summarize the chosen lesson" was told no file arrived."""

    turn = json.dumps({"turn_type": "study_question", "refers_to_attachment": False,
                       "refers_to_selected_material": True})
    run = _run_m53_library_answer(monkeypatch, question="لخص لي الدرس المختار", raw="الدرس عن القرنية.",
                                  mode="general", turn=turn, attachment_logprobs=YES)
    assert run.attachment_calls == []
    assert style_prompts.MISSING_ATTACHMENT_FACT not in _last_user(run)
