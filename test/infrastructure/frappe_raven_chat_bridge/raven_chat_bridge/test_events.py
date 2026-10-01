"""Browser-originated bridge authorization tests without a Frappe site."""

from __future__ import annotations

import importlib
import inspect
import sys
import types
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def _events(monkeypatch: pytest.MonkeyPatch, *, user: str):
    for module_name in tuple(sys.modules):
        if module_name == "raven_chat_bridge" or module_name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {}
    frappe.session = types.SimpleNamespace(user=user)
    frappe.has_permission = lambda *_args, **_kwargs: True
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.PermissionError = PermissionError
    frappe.ValidationError = ValueError
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    return importlib.import_module("raven_chat_bridge.events")


@pytest.mark.parametrize("user", ["Guest", "Administrator", ""])
def test_browser_owner_resolution_rejects_non_student_identities_before_thread_lookup(
    monkeypatch: pytest.MonkeyPatch, user: str
) -> None:
    events = _events(monkeypatch, user=user)

    with pytest.raises(PermissionError, match="authenticated student session"):
        events._session_owner_for_thread("native-thread")


class _MembershipDB:
    def __init__(self) -> None:
        self.members = {("thread-1", "raven-user-1")}

    def exists(self, doctype: str, filters: dict[str, str]) -> bool:
        assert doctype == "Raven Channel Member"
        return (filters["channel_id"], filters["user_id"]) in self.members


def test_current_membership_is_checked_against_database_not_cached_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _events(monkeypatch, user="student@example.invalid")
    db = _MembershipDB()
    events.frappe.db = db

    # Simulate a stale positive Raven permission cache in the same process.
    events.frappe.has_permission = lambda *_args, **_kwargs: True
    assert events._has_current_channel_access("student@example.invalid", "raven-user-1", "thread-1") is True

    db.members.clear()
    assert events._has_current_channel_access("student@example.invalid", "raven-user-1", "thread-1") is False


def test_unsigned_callback_with_missing_form_fields_reaches_safe_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frappe must not turn missing callback fields into a Python 500.

    Defaults let the handler run its normal validation/authentication path;
    an unauthenticated caller receives a controlled 4xx response from Frappe
    rather than a dispatcher argument-binding traceback.
    """

    events = _events(monkeypatch, user="Guest")
    signature = inspect.signature(events.deliver_job_result)
    for name in (
        "job_id",
        "owner_user_id",
        "channel_id",
        "question_message_id",
        "reply_message_id",
        "reply",
        "question_digest",
    ):
        assert signature.parameters[name].default is None
    with pytest.raises(ValueError, match="job_id"):
        events.deliver_job_result()


def test_edited_source_with_a_mismatched_marker_records_stale_without_queueing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missed historical edit must not be repaired by guessing a revision."""
    events = _events(monkeypatch, user="student@example.invalid")
    before = types.SimpleNamespace(text="previous text")
    edited = types.SimpleNamespace(
        name="source-1",
        owner="student@example.invalid",
        is_bot_message=False,
        rag_chat_handoff_channel_id="thread-1",
        text="changed text",
    )
    records: list[dict[str, str]] = []

    class _Timing:
        @classmethod
        def start(cls, **kwargs):
            assert kwargs == {"source_id": "source-1"}
            return cls()

        def record(self, **kwargs):
            records.append(kwargs)

    monkeypatch.setattr(events, "BridgeTiming", _Timing)
    monkeypatch.setattr(events, "_feature_enabled", lambda: True)
    monkeypatch.setattr(events, "_is_text_message", lambda _doc: True)
    monkeypatch.setattr(events, "_document_before_save", lambda _doc: before)
    monkeypatch.setattr(events, "_text", lambda doc: doc.text)
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda *_args: object())
    monkeypatch.setattr(events, "_verify_question", lambda *_args: True)
    monkeypatch.setattr(events, "_claim_edited_revision", lambda **_kwargs: None)
    monkeypatch.setattr(events, "_enqueue_handoff", lambda **_kwargs: pytest.fail("must not queue stale edit"))

    events.enqueue_edited_student_message(edited)

    assert records == [{"stage": "source_revision", "status": "stale_source"}]


def _callback_fields(events, *, revision: int = 2, reply_id: str = "reply-2") -> dict[str, object]:
    question = "canonical student question"
    return {
        "job_id": "job-2",
        "owner_user_id": "student@example.invalid",
        "channel_id": "thread-1",
        "question_message_id": "question-1",
        "source_revision": revision,
        "reply_message_id": reply_id,
        "reply": "safe assistant answer",
        "question_digest": events._question_digest(question),
    }


def _stub_callback_identifiers(monkeypatch: pytest.MonkeyPatch, events) -> None:
    monkeypatch.setattr(events, "_job_identifier", lambda *_args: "job-2")
    monkeypatch.setattr(events, "_reply_identifier", lambda *_args: "reply-2")


def test_callback_authentication_uses_only_the_service_request_verifier(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="Guest")
    events.frappe.conf = {"raven_service_auth_mode": "signed"}
    events.frappe.request = types.SimpleNamespace(method="POST", headers={"Content-Length": "12"})
    captured: list[dict[str, object]] = []

    def verified(**kwargs) -> None:
        captured.append(kwargs)

    monkeypatch.setattr(events, "verify_frappe_request", verified)
    events._require_callback_request(
        purpose=events.service_purpose("result-write"),
        owner_user_id="student@example.invalid",
        channel_id="thread-1",
    )

    assert captured == [{
        "purpose": events.service_purpose("result-write"),
        "owner_user_id": "student@example.invalid",
        "channel_id": "thread-1",
    }]


def test_callback_stale_revision_or_digest_is_denied_before_any_reply_write(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="Guest")
    _stub_callback_identifiers(monkeypatch, events)
    events.frappe.local = types.SimpleNamespace(response={})
    monkeypatch.setattr(events, "_require_callback_request", lambda **_kwargs: None)
    monkeypatch.setattr(events, "_locked_current_callback_source", lambda **_kwargs: (None, ""))
    monkeypatch.setattr(events, "_send_once_as_student_bot", lambda **_kwargs: pytest.fail("stale callback must not write"))

    with pytest.raises(ValueError, match="stale_source"):
        events.deliver_job_result(**_callback_fields(events))
    assert events.frappe.local.response == {"http_status_code": 409}


def test_locked_callback_source_requires_the_current_revision_and_exact_question_digest(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="Guest")
    question = "canonical student question"
    marker = {
        events.HANDOFF_QUESTION_DIGEST_FIELD: events._question_digest(question),
        events.HANDOFF_SOURCE_REVISION_FIELD: 2,
    }
    events.frappe.db = types.SimpleNamespace(get_value=lambda *_args, **_kwargs: marker)
    source = types.SimpleNamespace(name="question-1")
    monkeypatch.setattr(events, "_callback_source_or_404", lambda _question_id: source)
    monkeypatch.setattr(events, "_text", lambda _source: question)

    assert events._locked_current_callback_source(
        question_message_id="question-1", source_revision=2, question_digest=events._question_digest(question)
    ) == (source, question)
    assert events._locked_current_callback_source(
        question_message_id="question-1", source_revision=1, question_digest=events._question_digest(question)
    ) == (None, "")
    assert events._locked_current_callback_source(
        question_message_id="question-1", source_revision=2, question_digest="0" * 64
    ) == (None, "")


def test_callback_wrong_thread_owner_or_bot_is_denied_before_any_reply_write(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="Guest")
    _stub_callback_identifiers(monkeypatch, events)
    events.frappe.local = types.SimpleNamespace(response={})
    monkeypatch.setattr(events, "_require_callback_request", lambda **_kwargs: None)
    monkeypatch.setattr(events, "_locked_current_callback_source", lambda **_kwargs: (object(), "canonical student question"))
    monkeypatch.setattr(events, "_authorized_request", lambda *_args: None)
    monkeypatch.setattr(events, "_send_once_as_student_bot", lambda **_kwargs: pytest.fail("denied callback must not write"))

    with pytest.raises(PermissionError, match="forbidden"):
        events.deliver_job_result(**_callback_fields(events))
    assert events.frappe.local.response == {"http_status_code": 403}


def test_callback_rejects_an_unexpected_deterministic_reply_id_before_source_or_reply_work(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="Guest")
    _stub_callback_identifiers(monkeypatch, events)
    monkeypatch.setattr(events, "_require_callback_request", lambda **_kwargs: None)
    monkeypatch.setattr(events, "_locked_current_callback_source", lambda **_kwargs: pytest.fail("unexpected ID must fail first"))

    with pytest.raises(ValueError, match="reply ID"):
        events.deliver_job_result(**_callback_fields(events, reply_id="wrong-reply"))


def test_callback_success_returns_the_confirmed_receipt_and_emits_only_safe_timing_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="Guest")
    _stub_callback_identifiers(monkeypatch, events)
    events.frappe.local = types.SimpleNamespace(response={})
    sent: list[dict[str, object]] = []
    states: list[dict[str, object]] = []
    timings: list[dict[str, object]] = []

    class _Timing:
        @classmethod
        def start(cls, **kwargs):
            timings.append({"start": kwargs})
            return cls()

        def record(self, **kwargs) -> None:
            timings.append({"record": kwargs})

    monkeypatch.setattr(events, "BridgeTiming", _Timing)
    monkeypatch.setattr(events, "_require_callback_request", lambda **_kwargs: None)
    monkeypatch.setattr(events, "_locked_current_callback_source", lambda **_kwargs: (object(), "canonical student question"))
    monkeypatch.setattr(events, "_authorized_request", lambda *_args: types.SimpleNamespace(raven_user="bot-raven-user"))
    monkeypatch.setattr(
        events,
        "_send_once_as_student_bot",
        lambda **kwargs: sent.append(kwargs) or "native-reply-1",
    )
    monkeypatch.setattr(events, "_set_handoff_state", lambda *args, **kwargs: states.append({"args": args, "kwargs": kwargs}))

    first = events.deliver_job_result(**_callback_fields(events))
    second = events.deliver_job_result(**_callback_fields(events))

    assert first == second == {"job_id": "job-2", "status": "delivered", "raven_reply_message_id": "native-reply-1"}
    assert [item["reply_id"] for item in sent] == ["reply-2", "reply-2"]
    assert all(item["kwargs"]["source_revision"] == 2 for item in states)
    serialized_timing = repr(timings)
    assert "safe assistant answer" not in serialized_timing
    assert "canonical student question" not in serialized_timing


def test_deterministic_reply_duplicate_accepts_exact_normalized_text_and_rejects_changed_data(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="Guest")
    expected_html = events._safe_raven_html("line one\nline two")

    class _DB:
        def __init__(self, existing) -> None:
            self.existing = existing

        def get_value(self, _doctype, _name, _fields):
            return self.existing

    bot = types.SimpleNamespace(raven_user="bot-raven-user")
    events.frappe.db = _DB(("thread-1", 1, "bot-raven-user", expected_html, "reply-2"))
    assert events._send_once_as_student_bot(channel_id="thread-1", bot=bot, reply_id="reply-2", reply="line one\nline two") == "reply-2"

    events.frappe.db = _DB(("other-thread", 1, "bot-raven-user", expected_html, "reply-2"))
    with pytest.raises(ValueError, match="conflicts"):
        events._send_once_as_student_bot(channel_id="thread-1", bot=bot, reply_id="reply-2", reply="line one\nline two")


def _handoff_runtime(monkeypatch: pytest.MonkeyPatch, events):
    """Install only the synchronous boundaries around bridge job acceptance."""

    events.frappe.local = types.SimpleNamespace(site="raven.localhost")
    monkeypatch.setattr(events, "_source_revision_is_current", lambda *_args: True)
    monkeypatch.setattr(events, "_authorized_request", lambda *_args: object())
    monkeypatch.setattr(events, "_increment_handoff_attempts", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(events, "_service_url", lambda: "https://rag-chat.example.invalid")
    timings: list[dict[str, object]] = []

    class _Timing:
        @classmethod
        def start(cls, **kwargs):
            timings.append({"start": kwargs})
            return cls()

        def record(self, **kwargs) -> None:
            timings.append({"record": kwargs})

    monkeypatch.setattr(events, "BridgeTiming", _Timing)
    return timings


def test_handoff_acceptance_marks_only_the_matching_revision_after_a_deterministic_202_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bridge accepts only the API receipt for this exact source revision."""

    import json

    events = _events(monkeypatch, user="student@example.invalid")
    timings = _handoff_runtime(monkeypatch, events)
    captured: dict[str, object] = {}
    accepted: list[tuple[tuple[object, ...], dict[str, object]]] = []
    channel_id, question_id, revision = "thread-1", "question-1", 2
    expected_job = events._job_identifier(channel_id, question_id, revision)
    expected_reply = events._reply_identifier(channel_id, question_id, revision)

    def headers(**kwargs):
        captured["headers"] = kwargs
        return {"X-Signed": "test"}

    class _Response:
        status_code = 202

        @staticmethod
        def json():
            return {
                "job_id": expected_job,
                "reply_message_id": expected_reply,
                "source_revision": revision,
                "status": "pending",
            }

    def post(url, **kwargs):
        captured["url"] = url
        captured["request"] = kwargs
        return _Response()

    monkeypatch.setattr(events, "_outbound_headers", headers)
    monkeypatch.setattr(events.requests, "post", post)
    monkeypatch.setattr(events, "_mark_accepted", lambda *args, **kwargs: accepted.append((args, kwargs)))
    monkeypatch.setattr(events, "_mark_retryable", lambda *_args, **_kwargs: pytest.fail("valid receipt must not retry"))

    events.call_chat_service(
        channel_id=channel_id,
        user="student@example.invalid",
        question_id=question_id,
        question="Explain the topic",
        source_revision=revision,
    )

    assert captured["url"] == "https://rag-chat.example.invalid/v1/raven/jobs"
    assert json.loads(captured["request"]["data"]) == {
        "owner_user_id": "student@example.invalid",
        "channel_id": channel_id,
        "question_message_id": question_id,
        "source_revision": revision,
        "question": "Explain the topic",
    }
    assert captured["headers"] == {
        "method": "POST",
        "url": "https://rag-chat.example.invalid/v1/raven/jobs",
        "purpose": events.service_purpose("jobs"),
        "user": "student@example.invalid",
        "channel_id": channel_id,
        "body": captured["request"]["data"],
    }
    assert accepted == [((question_id, expected_job), {"source_revision": revision})]
    assert {entry["record"]["status"] for entry in timings if "record" in entry} == {"accepted"}


@pytest.mark.parametrize("failure", ["transport", "invalid_json", "mismatched_receipt"])
def test_handoff_failures_are_retryable_without_accepting_or_delivering(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """Pre-dispatch failures leave this revision retryable and never write a reply."""

    events = _events(monkeypatch, user="student@example.invalid")
    _handoff_runtime(monkeypatch, events)
    retries: list[tuple[tuple[object, ...], dict[str, object]]] = []
    accepted: list[object] = []
    channel_id, question_id, revision = "thread-1", "question-1", 1

    monkeypatch.setattr(events, "_outbound_headers", lambda **_kwargs: {"X-Signed": "test"})
    monkeypatch.setattr(events, "_mark_retryable", lambda *args, **kwargs: retries.append((args, kwargs)))
    monkeypatch.setattr(events, "_mark_accepted", lambda *_args, **_kwargs: accepted.append("accepted"))
    monkeypatch.setattr(events, "_send_once_as_student_bot", lambda **_kwargs: pytest.fail("acceptance cannot deliver a reply"))

    if failure == "transport":
        def post(*_args, **_kwargs):
            raise events.requests.RequestException("test transport failure")
    elif failure == "invalid_json":
        class _InvalidJson:
            status_code = 202

            @staticmethod
            def json():
                raise ValueError("not json")

        def post(*_args, **_kwargs):
            return _InvalidJson()
    else:
        class _WrongReceipt:
            status_code = 202

            @staticmethod
            def json():
                return {
                    "job_id": "wrong-job",
                    "reply_message_id": "wrong-reply",
                    "source_revision": revision,
                    "status": "pending",
                }

        def post(*_args, **_kwargs):
            return _WrongReceipt()

    monkeypatch.setattr(events.requests, "post", post)
    events.call_chat_service(
        channel_id=channel_id,
        user="student@example.invalid",
        question_id=question_id,
        question="Explain the topic",
        source_revision=revision,
    )

    assert accepted == []
    assert retries == [((question_id, 1), {"source_revision": revision})]


def test_stale_handoff_worker_cannot_overwrite_a_newer_source_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    """A queued old revision returns before authorization or any S2S request."""

    events = _events(monkeypatch, user="student@example.invalid")
    events.frappe.local = types.SimpleNamespace(site="raven.localhost")
    states: list[tuple[tuple[object, ...], dict[str, object]]] = []
    monkeypatch.setattr(events, "_source_revision_is_current", lambda *_args: False)
    monkeypatch.setattr(events, "_stored_source_revision", lambda _question: 3)
    monkeypatch.setattr(events, "_set_handoff_state", lambda *args, **kwargs: states.append((args, kwargs)))
    monkeypatch.setattr(events, "_authorized_request", lambda *_args: pytest.fail("stale work must not authorize"))
    monkeypatch.setattr(events.requests, "post", lambda *_args, **_kwargs: pytest.fail("stale work must not call API"))

    events.call_chat_service(
        channel_id="thread-1",
        user="student@example.invalid",
        question_id="question-1",
        question="old text",
        source_revision=2,
    )

    assert states == []


def test_foreign_thread_history_is_denied_before_canonical_service_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """A browser session cannot turn another student's channel id into S2S metadata."""

    events = _events(monkeypatch, user="student-a@example.invalid")
    events.frappe.session = types.SimpleNamespace(user="student-a@example.invalid")
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda *_args: None)
    monkeypatch.setattr(events, "_service_json", lambda *_args, **_kwargs: pytest.fail("foreign thread must not call API"))

    with pytest.raises(PermissionError, match="not this student's assistant"):
        events.get_chat_history("foreign-thread", limit=1)


@pytest.mark.parametrize("action", ["history", "feedback", "event", "memory", "status"])
def test_foreign_thread_metadata_actions_never_call_the_canonical_api(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """Every public metadata action derives ownership before processing its body."""

    events = _events(monkeypatch, user="student-a@example.invalid")
    events.frappe.session = types.SimpleNamespace(user="student-a@example.invalid")
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda *_args: None)
    monkeypatch.setattr(events, "_service_json", lambda *_args, **_kwargs: pytest.fail("foreign thread must not call API"))

    with pytest.raises(PermissionError, match="not this student's assistant"):
        if action == "history":
            events.get_chat_history("foreign-thread", before="cursor", limit=1)
        elif action == "feedback":
            events.set_message_feedback("foreign-thread", "assistant-message", feedback="like")
        elif action == "event":
            events.record_chat_event("foreign-thread", "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222", "open")
        elif action == "memory":
            events.approve_memory_fact("foreign-thread", "student-message", kind="preference")
        else:
            events.handoff_status("foreign-thread", "student-message")


def test_owner_derived_feedback_uses_canonical_locator_and_metadata_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge derives identity server-side and sends only bounded native feedback fields."""

    events = _events(monkeypatch, user="student-a@example.invalid")
    events.frappe.local = types.SimpleNamespace(site="raven.localhost")
    events.frappe.session = types.SimpleNamespace(user="student-a@example.invalid")
    # This is the external Raven topology boundary. The bridge's actual
    # session-owner function must call it before constructing S2S metadata.
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda user, channel: object())
    captured: dict[str, object] = {}

    def service_json(method, path, payload=None, **kwargs):
        captured.update({"method": method, "path": path, "payload": payload, **kwargs})
        return {"status": "saved"}

    monkeypatch.setattr(events, "_service_json", service_json)
    result = events.set_message_feedback(
        "thread-a", "assistant-message-a", feedback="like", reason_code="clear", detail="useful", suggested_answer=None
    )

    assert result == {"status": "saved"}
    assert captured == {
        "method": "patch",
        "path": f"/v1/chats/{events._canonical_chat_locator('thread-a')}/messages/assistant-message-a/feedback",
        "payload": {"feedback": "like", "reason_code": "clear", "detail": "useful", "suggested_answer": None},
        "purpose": events.service_purpose("chat-metadata"),
        "user": "student-a@example.invalid",
        "channel_id": "thread-a",
        "params": None,
    }


def test_history_uses_an_owner_derived_canonical_cursor_request_and_rejects_an_excessive_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _events(monkeypatch, user="student-a@example.invalid")
    events.frappe.local = types.SimpleNamespace(site="raven.localhost")
    events.frappe.session = types.SimpleNamespace(user="student-a@example.invalid")
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda user, channel: object())
    captured: dict[str, object] = {}

    def service_json(method, path, payload=None, **kwargs):
        captured.update({"method": method, "path": path, "payload": payload, **kwargs})
        return {"items": []}

    monkeypatch.setattr(events, "_service_json", service_json)
    assert events.get_chat_history("thread-a", before="opaque%2Fcursor", limit=100) == {"items": []}
    assert captured == {
        "method": "get",
        "path": f"/v1/chats/{events._canonical_chat_locator('thread-a')}/messages",
        "payload": None,
        "params": {"limit": 100, "before": "opaque%2Fcursor"},
        "purpose": events.service_purpose("chat-metadata"),
        "user": "student-a@example.invalid",
        "channel_id": "thread-a",
    }

    with pytest.raises(ValueError, match="history limit"):
        events.get_chat_history("thread-a", limit=101)


def test_enqueue_handoff_defers_the_current_revision_until_after_the_raven_transaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _events(monkeypatch, user="student-a@example.invalid")
    events.frappe.local = types.SimpleNamespace(site="raven.localhost")
    enqueued: list[tuple[tuple[object, ...], dict[str, object]]] = []
    timings: list[dict[str, object]] = []

    class _Timing:
        @classmethod
        def start(cls, **kwargs):
            timings.append({"start": kwargs})
            return cls()

        def record(self, **kwargs):
            timings.append({"record": kwargs})

    monkeypatch.setattr(events, "BridgeTiming", _Timing)
    monkeypatch.setattr(events, "_queue_name", lambda: "short")
    monkeypatch.setattr(events, "_handoff_job_timeout", lambda: 35)
    monkeypatch.setattr(events.frappe, "enqueue", lambda *args, **kwargs: enqueued.append((args, kwargs)), raising=False)

    events._enqueue_handoff(
        channel_id="thread-a", user="student-a@example.invalid", question_id="message-a",
        question="Explain the topic", source_revision=2,
    )

    assert enqueued == [(
        ("raven_chat_bridge.events.call_chat_service",),
        {
            "queue": "short",
            "enqueue_after_commit": True,
            "job_name": "raven-chat:thread-a:message-a:2",
            "channel_id": "thread-a",
            "user": "student-a@example.invalid",
            "question_id": "message-a",
            "question": "Explain the topic",
            "source_revision": 2,
            "timeout": 35,
        },
    )]
    assert timings[-1] == {"record": {"stage": "source_handoff", "status": "queued"}}
