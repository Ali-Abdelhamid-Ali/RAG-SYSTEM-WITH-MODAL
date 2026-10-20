"""Browser-originated bridge authorization tests without a Frappe site."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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


def test_existing_assistant_cannot_enqueue_after_student_record_is_removed(monkeypatch) -> None:
    owner = "student@example.invalid"
    events = _events(monkeypatch, user=owner)
    has_student = [True]
    bot = types.SimpleNamespace(name="bot-1", student_user=owner, raven_user="bot-user", model_provider="Local LLM", is_ai_bot=True)
    thread = types.SimpleNamespace(is_thread=True, is_ai_thread=True, is_dm_thread=True, thread_bot=bot.name, channel_name="root-1")
    parent = types.SimpleNamespace(is_direct_message=True, is_thread=False, dm_user_1="student-raven", dm_user_2="bot-user")
    reads = []

    def get_value(doctype, filters, fields, **kwargs):
        reads.append(doctype)
        if doctype == "User":
            return 1
        if doctype == "Raven User":
            return {"type": "Bot", "bot": bot.name, "enabled": 1} if kwargs.get("as_dict") else "student-raven"
        return {"Raven Bot": bot.name, "Raven Message": "parent-1"}[doctype]

    def exists(doctype, filters):
        if doctype == "Student":
            assert filters == {"user": owner}
            return has_student[0]
        assert doctype == "Raven Channel Member"
        return True

    events.frappe.db = types.SimpleNamespace(get_value=get_value, exists=exists)
    events.frappe.get_doc = lambda doctype, name: {("Raven Bot", "bot-1"): bot, ("Raven Channel", "thread-1"): thread, ("Raven Channel", "parent-1"): parent}[(doctype, name)]
    monkeypatch.setattr(events, "has_configured_student_role", lambda user: user == owner)
    monkeypatch.setattr(events, "_feature_enabled", lambda: True)
    monkeypatch.setattr(events, "_is_text_message", lambda doc: True)
    monkeypatch.setattr(events, "_text", lambda doc: "Question")
    monkeypatch.setattr(events, "capture_library_selection_for_source", lambda doc: None)
    queued = []
    monkeypatch.setattr(events, "enqueue_verified_handoff", lambda **kwargs: queued.append(kwargs))
    message = types.SimpleNamespace(name="message-1", channel_id="thread-1", owner=owner)
    events.enqueue_student_message(message)
    assert len(queued) == 1

    has_student[0] = False
    reads.clear()
    events.enqueue_student_message(message)
    assert len(queued) == 1
    assert reads == ["User"]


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
        "lms_access_contract": "lms-access-v1",
        "lms_source_lessons": [],
    }


def _stub_callback_identifiers(monkeypatch: pytest.MonkeyPatch, events) -> None:
    monkeypatch.setattr(events, "_job_identifier", lambda *_args: "job-2")
    monkeypatch.setattr(events, "_reply_identifier", lambda *_args: "reply-2")


def test_callback_authentication_uses_only_the_service_request_verifier(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="Guest")
    events.frappe.conf = {"raven_service_auth_mode": "signed", "raven_chat_bridge_enabled": 1}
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


@pytest.mark.parametrize("enabled", [None, False, 0, ""])
def test_a_disabled_bridge_refuses_every_signed_callback_before_verifying_it(
    monkeypatch: pytest.MonkeyPatch, enabled: object
) -> None:
    """After ``after_migrate`` switches the bridge off, the API may neither write nor read Raven."""

    events = _events(monkeypatch, user="Guest")
    events.frappe.conf = {"raven_service_auth_mode": "signed"}
    if enabled is not None:
        events.frappe.conf["raven_chat_bridge_enabled"] = enabled
    events.frappe.request = types.SimpleNamespace(method="POST", headers={"Content-Length": "12"})
    _stub_callback_identifiers(monkeypatch, events)
    monkeypatch.setattr(events, "verify_frappe_request", lambda **_kwargs: pytest.fail("verified while disabled"))
    monkeypatch.setattr(events, "_locked_current_callback_source", lambda **_kwargs: pytest.fail("read while disabled"))
    monkeypatch.setattr(events, "_send_once_as_student_bot", lambda **_kwargs: pytest.fail("wrote while disabled"))
    reader = importlib.import_module("raven_chat_bridge.native_reader")
    monkeypatch.setattr(reader, "_verified_source", lambda **_kwargs: pytest.fail("read while disabled"))

    with pytest.raises(PermissionError, match="Raven bridge is disabled"):
        events.deliver_job_result(**_callback_fields(events))
    with pytest.raises(PermissionError, match="Raven bridge is disabled"):
        reader.resolve_native_source(
            owner_user_id="student@example.invalid", channel_id="thread-1", message_id="question-1", expected_role="user",
        )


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


def test_callback_missing_lms_access_contract_denies_before_reply_write(monkeypatch):
    events = _events(monkeypatch,user='Guest')
    _stub_callback_identifiers(monkeypatch,events)
    events.frappe.local=types.SimpleNamespace(response={})
    monkeypatch.setattr(events,'_require_callback_request',lambda **kw:None)
    monkeypatch.setattr(events,'_locked_current_callback_source',lambda **kw:(object(),'canonical student question'))
    monkeypatch.setattr(events,'_authorized_request',lambda *a:types.SimpleNamespace(raven_user='bot-raven-user'))
    monkeypatch.setattr(events,'_send_once_as_student_bot',lambda **kw:pytest.fail('missing lesson contract must not write'))
    fields=_callback_fields(events);fields.pop('lms_access_contract')
    with pytest.raises(PermissionError,match='lesson access'):events.deliver_job_result(**fields)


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
    monkeypatch.setattr(events, "source_library_selection", lambda _source: None)
    monkeypatch.setattr(events, "_batch_image_attachment_id", lambda *_args, **_kwargs: None)
    events.frappe.get_doc = lambda *_args, **_kwargs: types.SimpleNamespace()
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


def test_handoff_status_projects_only_safe_terminal_metadata_after_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="student-a@example.invalid")
    source = types.SimpleNamespace(
        rag_chat_handoff_state="delivered",
        rag_chat_job_id="job-a",
        rag_chat_handoff_attempts=1,
        rag_chat_source_revision=1,
        text="student question",
    )
    monkeypatch.setattr(events, "_session_owner_for_thread", lambda _channel: "student-a@example.invalid")
    monkeypatch.setattr(events.frappe, "get_doc", lambda *_args: source, raising=False)
    monkeypatch.setattr(events, "_verify_question", lambda *_args: True)
    monkeypatch.setattr(events, "_text", lambda _source: "student question")
    monkeypatch.setattr(events, "_valid_source_revision", lambda value: value)
    monkeypatch.setattr(
        events,
        "_service_json",
        lambda *_args, **_kwargs: {
            "job_id": "job-a",
            "status": "delivered",
            "updated_at": "2026-10-01T12:00:00Z",
            "terminal": {"outcome": "model", "finish_reason": "length", "fallback_status": "none"},
        },
    )

    result = events.handoff_status("thread-a", "question-a")

    assert result["status"] == "delivered"
    assert result["terminal"] == {"outcome": "model", "finish_reason": "length", "fallback_status": "none"}


def test_handoff_status_drops_malformed_terminal_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="student-a@example.invalid")
    source = types.SimpleNamespace(
        rag_chat_handoff_state="accepted",
        rag_chat_job_id="job-a",
        rag_chat_handoff_attempts=1,
        rag_chat_source_revision=1,
        text="student question",
    )
    monkeypatch.setattr(events, "_session_owner_for_thread", lambda _channel: "student-a@example.invalid")
    monkeypatch.setattr(events.frappe, "get_doc", lambda *_args: source, raising=False)
    monkeypatch.setattr(events, "_verify_question", lambda *_args: True)
    monkeypatch.setattr(events, "_text", lambda _source: "student question")
    monkeypatch.setattr(events, "_valid_source_revision", lambda value: value)
    monkeypatch.setattr(
        events,
        "_service_json",
        lambda *_args, **_kwargs: {
            "job_id": "job-a",
            "status": "delivered",
            "terminal": {"outcome": "model", "finish_reason": "provider-debug", "fallback_status": "none"},
        },
    )

    assert "terminal" not in events.handoff_status("thread-a", "question-a")


@pytest.mark.parametrize("terminal", [
    {"outcome": "model", "finish_reason": "length", "fallback_status": "none"},
    {"outcome": "no_context", "finish_reason": None, "fallback_status": "no_context"},
    {"outcome": "clarification", "finish_reason": None, "fallback_status": "clarification"},
])
def test_reply_terminal_is_scoped_to_the_verified_bot_and_never_leaks_extra_fields(monkeypatch: pytest.MonkeyPatch, terminal) -> None:
    events = _events(monkeypatch, user="student-a@example.invalid")
    bot = types.SimpleNamespace(raven_user="bot-a")
    reply = types.SimpleNamespace(channel_id="thread-a", is_bot_message=True, bot="bot-a", creation=None)
    monkeypatch.setattr(events, "_session_owner_for_thread", lambda _channel: "student-a@example.invalid")
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda *_args: bot)
    monkeypatch.setattr(events.frappe, "get_doc", lambda *_args: reply, raising=False)
    monkeypatch.setattr(
        events,
        "_service_json",
        lambda *_args, **_kwargs: {
            "state": "available",
            "terminal": terminal,
        },
    )
    assert events.answer_completion_for_reply("thread-a", "reply-a") == {
        "state": "available",
        "terminal": terminal,
    }

    monkeypatch.setattr(events, "_authorized_thread_bot", lambda *_args: None)
    monkeypatch.setattr(events, "_service_json", lambda *_args, **_kwargs: pytest.fail("foreign reply must not call API"))
    with pytest.raises(PermissionError):
        events.answer_completion_for_reply("thread-a", "reply-a")


def test_reply_terminal_receipt_grace_never_caches_none_and_later_exposes_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bridge-created reply may precede its durable receipt by a few seconds."""

    events = _events(monkeypatch, user="student-a@example.invalid")
    bot = types.SimpleNamespace(raven_user="bot-a")
    reply = types.SimpleNamespace(
        channel_id="thread-a",
        is_bot_message=True,
        bot="bot-a",
        creation=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(events, "_session_owner_for_thread", lambda _channel: "student-a@example.invalid")
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda *_args: bot)
    monkeypatch.setattr(events.frappe, "get_doc", lambda *_args: reply, raising=False)
    responses = iter(
        (
            {"state": "none", "terminal": None},
            {"state": "available", "terminal": {"outcome": "model", "finish_reason": "length", "fallback_status": "none"}},
        )
    )
    monkeypatch.setattr(events, "_service_json", lambda *_args, **_kwargs: next(responses))
    monkeypatch.setattr(events, "_reply_is_within_citation_receipt_grace", lambda _reply: True)

    assert events.answer_completion_for_reply("thread-a", "reply-a") == {"state": "pending", "terminal": None}
    assert events.answer_completion_for_reply("thread-a", "reply-a") == {
        "state": "available",
        "terminal": {"outcome": "model", "finish_reason": "length", "fallback_status": "none"},
    }


def test_reply_terminal_keeps_none_after_receipt_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="student-a@example.invalid")
    bot = types.SimpleNamespace(raven_user="bot-a")
    reply = types.SimpleNamespace(
        channel_id="thread-a",
        is_bot_message=True,
        bot="bot-a",
        creation=datetime.now(timezone.utc) - timedelta(seconds=6),
    )
    monkeypatch.setattr(events, "_session_owner_for_thread", lambda _channel: "student-a@example.invalid")
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda *_args: bot)
    monkeypatch.setattr(events.frappe, "get_doc", lambda *_args: reply, raising=False)
    monkeypatch.setattr(events, "_service_json", lambda *_args, **_kwargs: {"state": "none", "terminal": None})
    monkeypatch.setattr(events, "_reply_is_within_citation_receipt_grace", lambda _reply: False)

    assert events.answer_completion_for_reply("thread-a", "reply-a") == {"state": "none", "terminal": None}


def test_owner_derived_feedback_uses_canonical_locator_and_metadata_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge derives identity server-side and sends only bounded native feedback fields."""

    events = _events(monkeypatch, user="student-a@example.invalid")
    events.frappe.local = types.SimpleNamespace(site="raven.localhost")
    events.frappe.session = types.SimpleNamespace(user="student-a@example.invalid")
    # This is the external Raven topology boundary. The bridge's actual
    # session-owner function must call it before constructing S2S metadata.
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda user, channel: object())
    captured: dict[str, object] = {}

    native_feedback = importlib.import_module('raven_chat_bridge.native_feedback')
    def set_intent(message_id, **kwargs):
        captured.update({"message_id": message_id, **kwargs})
        return {"status": "queued"}

    monkeypatch.setattr(native_feedback, "set_intent", set_intent)
    monkeypatch.setattr(events, "_service_json", lambda *a, **kw: pytest.fail('button must not bypass durable outbox'))
    result = events.set_message_feedback(
        "thread-a", "assistant-message-a", feedback="like", reason_code="clear", detail="useful", suggested_answer=None
    )

    assert result == {"status": "queued"}
    assert captured == {
        "message_id": "assistant-message-a",
        "payload": {"feedback": "like", "reason_code": "clear", "detail": "useful", "suggested_answer": None},
        "owner": "student-a@example.invalid",
        "channel_id": "thread-a",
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


def test_handoff_reads_only_the_source_persisted_library_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    events = _events(monkeypatch, user="student@example.invalid")
    _handoff_runtime(monkeypatch, events)
    selected = {
        "course_ref": "course/" + "a" * 64,
        "chapter_refs": ["chapter:one"],
        "private_resource_ids": ["00000000-0000-4000-8000-000000000001"],
    }
    source = types.SimpleNamespace(name="question-1", rag_library_selection_json=json.dumps(selected))
    events.frappe.get_doc = lambda *_args, **_kwargs: source
    monkeypatch.setattr(events, "source_library_selection", lambda actual: selected if actual is source else pytest.fail("must use source row"))
    monkeypatch.setattr(events, "_batch_image_attachment_id", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(events, "_outbound_headers", lambda **_kwargs: {"X-Signed": "test"})
    monkeypatch.setattr(events, "_mark_accepted", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(events, "bind_library_course_after_acceptance", lambda *_args, **_kwargs: None)

    revision = 1
    class _Response:
        status_code = 202
        @staticmethod
        def json():
            return {
                "job_id": events._job_identifier("thread-1", "question-1", revision),
                "reply_message_id": events._reply_identifier("thread-1", "question-1", revision),
                "source_revision": revision,
                "status": "pending",
            }

    captured: dict[str, bytes] = {}
    monkeypatch.setattr(events.requests, "post", lambda _url, **kwargs: (captured.update(data=kwargs["data"]) or _Response()))
    events.call_chat_service(channel_id="thread-1", user="student@example.invalid", question_id="question-1", question="Question", source_revision=revision)

    assert json.loads(captured["data"])["library_selection"] == selected


def test_an_image_without_a_bridge_selection_is_handed_to_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """M13 T15: the no-patch bridge sends no selection, so an image goes alone.

    The student chose courses with chat commands; the API rebuilds the
    selection, image included, from the conversation's choice.  Before T15 the
    bridge failed the handoff here (``image_without_library_selection``).
    """
    import json

    events = _events(monkeypatch, user="student@example.invalid")
    timings = _handoff_runtime(monkeypatch, events)
    source = types.SimpleNamespace(name="question-1")
    events.frappe.get_doc = lambda *_args, **_kwargs: source
    monkeypatch.setattr(events, "source_library_selection", lambda _source: None)
    monkeypatch.setattr(events, "_batch_image_attachment_id", lambda *_args, **_kwargs: "image-1")
    monkeypatch.setattr(events, "_outbound_headers", lambda **_kwargs: {"X-Signed": "test"})
    marked: list[object] = []
    monkeypatch.setattr(events, "_mark_accepted", lambda *args, **_kwargs: marked.append(args))
    failed: list[tuple[object, ...]] = []
    monkeypatch.setattr(events, "_set_handoff_state", lambda *args, **_kwargs: failed.append(args))
    monkeypatch.setattr(events, "bind_library_course_after_acceptance", lambda *_args, **_kwargs: None)

    revision = 1

    class _Response:
        status_code = 202

        @staticmethod
        def json():
            return {
                "job_id": events._job_identifier("thread-1", "question-1", revision),
                "reply_message_id": events._reply_identifier("thread-1", "question-1", revision),
                "source_revision": revision,
                "status": "pending",
            }

    captured: dict[str, bytes] = {}
    monkeypatch.setattr(events.requests, "post", lambda _url, **kwargs: (captured.update(data=kwargs["data"]) or _Response()))
    events.call_chat_service(channel_id="thread-1", user="student@example.invalid", question_id="question-1", question="What is this?", source_revision=revision)

    body = json.loads(captured["data"])
    assert body["image_attachment_id"] == "image-1"
    assert "library_selection" not in body
    assert not [args for args in failed if "failed" in args]
    assert marked, "the API receipt was not recorded"
    assert not any(
        entry.get("record", {}).get("status") == "image_without_library_selection" for entry in timings
    )


def test_batch_image_reference_requires_exactly_one_owned_image(monkeypatch: pytest.MonkeyPatch) -> None:
    events = _events(monkeypatch, user="student@example.invalid")
    source = types.SimpleNamespace(name="question-1", channel_id="parent-dm", message_batch_id="batch-1")
    seen: list[dict[str, object]] = []
    events.frappe.get_all = lambda *_args, **kwargs: (seen.append(kwargs) or [{"name": "image-1"}])

    assert events._batch_image_attachment_id(source, owner_user_id="student@example.invalid") == "image-1"
    assert seen[0]["filters"] == {
        "channel_id": "parent-dm", "owner": "student@example.invalid", "message_batch_id": "batch-1",
        "is_bot_message": 0, "message_type": "Image",
    }

    events.frappe.get_all = lambda *_args, **_kwargs: [{"name": "image-1"}, {"name": "image-2"}]
    with pytest.raises(ValueError, match="exactly one"):
        events._batch_image_attachment_id(source, owner_user_id="student@example.invalid")


def test_library_citations_forward_only_exact_owner_revision_and_safe_display_fields(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    source = types.SimpleNamespace(name="source-1", owner="student-a", text="Question", rag_chat_source_revision=2)
    module.frappe.get_doc = lambda *_args: source
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_verify_question", lambda *_args: True)
    monkeypatch.setattr(module, "_text", lambda _source: "Question")
    seen = {}
    def service(method, path, payload, **kwargs):
        seen.update(method=method, path=path, payload=payload, kwargs=kwargs)
        return {"citations": [{"label": "S1", "title": "Eye anatomy", "page_number_zero_based": 2, "rank": 1, "scope": "public"}]}
    monkeypatch.setattr(module, "_service_json", service)
    monkeypatch.setattr(module, "service_purpose", lambda _name: "jobs")

    assert module.library_citations("thread-a", "source-1") == {"citations": [{"label": "S1", "title": "Eye anatomy", "page_number_zero_based": 2, "rank": 1, "scope": "public"}]}
    assert seen["path"] == "/v1/raven/jobs/citations"
    assert seen["payload"] == {"owner_user_id": "student-a", "channel_id": "thread-a", "question_message_id": "source-1", "source_revision": 2}


def test_library_citations_for_reply_verifies_the_assigned_bot_before_s2s(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    reply = types.SimpleNamespace(channel_id="thread-a", is_bot_message=True, bot="raven-bot-a")
    module.frappe.get_doc = lambda *_args: reply
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="raven-bot-a"))
    seen = {}
    def service(method, path, payload, **kwargs):
        seen.update(method=method, path=path, payload=payload, kwargs=kwargs)
        return {"state": "available", "citations": [{"label": "S1", "title": "Eye anatomy", "page_number_zero_based": 0, "rank": 1, "scope": "private"}]}
    monkeypatch.setattr(module, "_service_json", service)
    monkeypatch.setattr(module, "service_purpose", lambda _name: "jobs")

    result = module.library_citations_for_reply("thread-a", "reply-a")

    assert result == {"state": "available", "citations": [{"label": "S1", "title": "Eye anatomy", "page_number_zero_based": 0, "rank": 1, "scope": "private"}]}
    assert seen["path"] == "/v1/raven/jobs/citations/reply"
    assert seen["payload"] == {"owner_user_id": "student-a", "channel_id": "thread-a", "reply_message_id": "reply-a"}


@pytest.mark.parametrize("roles", [[], ["Student"], ["Student", "Website Manager"]])
def test_library_relevance_denies_students_before_lookup_or_service(monkeypatch, roles):
    module = _events(monkeypatch, user="student-a")
    module.frappe.get_roles = lambda user: roles
    module.frappe.conf["developer_mode"] = 1
    def forbidden(*args, **kwargs):
        raise AssertionError("student must be rejected before thread or service access")
    monkeypatch.setattr(module, "_session_owner_for_thread", forbidden)
    monkeypatch.setattr(module, "_service_json", forbidden)
    with pytest.raises(PermissionError, match="developer diagnostics"):
        module.library_relevance_for_reply("thread-a", "reply-a")


def test_library_relevance_administrator_still_has_no_cross_student_owner_bypass(monkeypatch):
    module = _events(monkeypatch, user="Administrator")
    with pytest.raises(PermissionError, match="authenticated student session"):
        module.library_relevance_for_reply("thread-a", "reply-a")


def test_privileged_diagnostic_uses_verified_target_owner_without_changing_session(monkeypatch):
    module = _events(monkeypatch, user='Administrator')
    provisioning = importlib.import_module('raven_chat_bridge.provisioning')
    checked=[]
    monkeypatch.setattr(module,'require_student_eligibility',lambda owner:checked.append(owner))
    bot=types.SimpleNamespace(name='bot-a',raven_user='bot-raven-a')
    monkeypatch.setattr(module,'_student_and_bot',lambda owner:('student-raven-a',bot)if owner=='student-a'else None)
    monkeypatch.setattr(module,'_has_current_channel_access',lambda owner,raven,channel:(owner,raven,channel)==('student-a','student-raven-a','thread-a'))
    monkeypatch.setattr(module,'_authorized_thread_bot',lambda owner,channel:bot if (owner,channel)==('student-a','thread-a')else None)
    module.frappe.get_doc=lambda *a:types.SimpleNamespace(channel_id='thread-a',is_bot_message=True,bot='bot-raven-a')
    monkeypatch.setattr(module,'service_purpose',lambda _: 'jobs')
    seen={}
    def service(method,path,payload,**kwargs):
        seen.update(payload=payload,**kwargs)
        assert module.frappe.session.user=='Administrator'
        return {'state':'none','sources':[]}
    monkeypatch.setattr(module,'_service_json',service)
    assert module.library_relevance_for_reply('thread-a','reply-a',target_owner_user_id='student-a')=={'state':'none','sources':[]}
    assert checked==['student-a']
    assert seen=={'payload':{'owner_user_id':'student-a','channel_id':'thread-a','reply_message_id':'reply-a'},'purpose':'jobs','user':'student-a','channel_id':'thread-a'}
    assert module.frappe.session.user=='Administrator'


@pytest.mark.parametrize('case',['student','ineligible_target','revoked','foreign_thread','foreign_reply','foreign_bot'])
def test_privileged_diagnostic_rejects_unverified_target_before_service(monkeypatch,case):
    module = _events(monkeypatch,user='student-a'if case=='student'else'Administrator')
    module.frappe.get_roles=lambda _:['LMS Student']
    provisioning=importlib.import_module('raven_chat_bridge.provisioning')
    def eligible(owner):
        if case=='ineligible_target':raise PermissionError('target ineligible')
    monkeypatch.setattr(module,'require_student_eligibility',eligible)
    bot=types.SimpleNamespace(raven_user='bot-raven-a')
    monkeypatch.setattr(module,'_student_and_bot',lambda _:('student-raven-a',bot))
    monkeypatch.setattr(module,'_has_current_channel_access',lambda *a:case!='revoked')
    monkeypatch.setattr(module,'_authorized_thread_bot',lambda *a:None if case=='foreign_thread'else bot)
    module.frappe.get_doc=lambda *a:types.SimpleNamespace(channel_id='foreign'if case=='foreign_reply'else'thread-a',is_bot_message=True,bot='foreign'if case=='foreign_bot'else'bot-raven-a')
    monkeypatch.setattr(module,'_service_json',lambda *a,**kw:pytest.fail('must deny before signed service call'))
    with pytest.raises(PermissionError):module.library_relevance_for_reply('thread-a','reply-a',target_owner_user_id='student-a')


def test_library_relevance_for_reply_forwards_only_label_and_paired_scores(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    module.frappe.get_roles = lambda user: ["System Manager"]
    reply = types.SimpleNamespace(channel_id="thread-a", is_bot_message=True, bot="raven-bot-a")
    module.frappe.get_doc = lambda *_args: reply
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="raven-bot-a"))
    monkeypatch.setattr(module, "service_purpose", lambda _name: "jobs")
    seen = {}
    def service(_method, path, payload, **_kwargs):
        seen.update(path=path, payload=payload)
        return {"state": "available", "sources": [{
            "label": "S1", "reranker_score": -2.0,
            "reranker_relevance": 0.11920292202211755, "reranker_relevance_transform": "sigmoid-v1",
        }]}
    monkeypatch.setattr(module, "_service_json", service)

    result = module.library_relevance_for_reply("thread-a", "reply-a")

    assert result == {"state": "available", "sources": [{
        "label": "S1", "reranker_score": -2.0,
        "reranker_relevance": 0.11920292202211755, "reranker_relevance_transform": "sigmoid-v1",
    }]}
    assert seen["path"] == "/v1/raven/jobs/relevance/reply"


def test_library_citations_for_reply_forwards_only_sorted_multi_page_metadata(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    reply = types.SimpleNamespace(channel_id="thread-a", is_bot_message=True, bot="raven-bot-a")
    module.frappe.get_doc = lambda *_args: reply
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="raven-bot-a"))
    monkeypatch.setattr(module, "service_purpose", lambda _name: "jobs")
    monkeypatch.setattr(
        module,
        "_service_json",
        lambda *_args, **_kwargs: {"state": "available", "citations": [{
            "label": "S1", "title": "Eye anatomy", "page_number_zero_based": None,
            "page_numbers_zero_based": [0, 1], "rank": 1, "scope": "private",
        }]},
    )

    assert module.library_citations_for_reply("thread-a", "reply-a") == {"state": "available", "citations": [{
        "label": "S1", "title": "Eye anatomy", "page_number_zero_based": None,
        "page_numbers_zero_based": [0, 1], "rank": 1, "scope": "private",
    }]}


@pytest.mark.parametrize("endpoint", ["library_citations", "library_citations_for_reply"])
@pytest.mark.parametrize("page_fields, valid", [
    ({"page_numbers_zero_based": [48, 49]}, True),
    ({}, False),
    ({"page_numbers_zero_based": None}, False),
    ({"page_numbers_zero_based": []}, False),
    ({"page_numbers_zero_based": [48]}, False),
    ({"page_numbers_zero_based": [49, 48]}, False),
    ({"page_numbers_zero_based": [48, 48]}, False),
    ({"page_numbers_zero_based": [False, 49]}, False),
    ({"page_numbers_zero_based": [48, 49], "unexpected": True}, False),
])
def test_citations_normalize_only_valid_omitted_null_scalar(monkeypatch, endpoint, page_fields, valid):
    module = _events(monkeypatch, user="student-a")
    source = types.SimpleNamespace(channel_id="thread-a", is_bot_message=True, bot="raven-bot-a")
    module.frappe.get_doc = lambda *_args: source
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="raven-bot-a"))
    monkeypatch.setattr(module, "_verify_question", lambda *_args: True)
    monkeypatch.setattr(module, "_text", lambda _source: "Question")
    monkeypatch.setattr(module, "service_purpose", lambda _name: "jobs")
    item = {"label": "S1", "title": "World report on vision", "rank": 1, "scope": "private", **page_fields}
    monkeypatch.setattr(module, "_service_json", lambda *_args, **_kwargs: {"state": "available", "citations": [item]})
    operation = getattr(module, endpoint)
    if not valid:
        with pytest.raises(module.frappe.ValidationError, match="citation response"):
            operation("thread-a", "source-a")
    else:
        result = operation("thread-a", "source-a")
        assert result["citations"] == [{**item, "page_number_zero_based": None}]


def test_library_citations_for_reply_rejects_a_single_page_that_contradicts_page_range(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    reply = types.SimpleNamespace(channel_id="thread-a", is_bot_message=True, bot="raven-bot-a")
    module.frappe.get_doc = lambda *_args: reply
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="raven-bot-a"))
    monkeypatch.setattr(module, "service_purpose", lambda _name: "jobs")
    monkeypatch.setattr(
        module,
        "_service_json",
        lambda *_args, **_kwargs: {"state": "available", "citations": [{
            "label": "S1", "title": "Eye anatomy", "page_number_zero_based": 0,
            "page_numbers_zero_based": [0, 1], "rank": 1, "scope": "private",
        }]},
    )

    with pytest.raises(module.frappe.ValidationError, match="citation response"):
        module.library_citations_for_reply("thread-a", "reply-a")


def test_library_citations_for_fresh_verified_reply_stays_pending_until_delivery_receipt(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    now = module.datetime(2026, 10, 1, 17, 0, tzinfo=module.timezone.utc)
    reply = types.SimpleNamespace(
        channel_id="thread-a",
        is_bot_message=True,
        bot="raven-bot-a",
        creation=now - module.timedelta(seconds=1),
    )
    module.frappe.get_doc = lambda *_args: reply
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="raven-bot-a"))
    monkeypatch.setattr(module, "_service_json", lambda *_args, **_kwargs: {"state": "none", "citations": []})
    monkeypatch.setattr(module, "_reply_is_within_citation_receipt_grace", lambda _reply: True)

    assert module.library_citations_for_reply("thread-a", "reply-a") == {"state": "pending", "citations": []}


def test_library_citations_for_reply_keeps_terminal_none_after_receipt_grace(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    reply = types.SimpleNamespace(
        channel_id="thread-a",
        is_bot_message=True,
        bot="raven-bot-a",
        creation=module.datetime(2026, 10, 1, 16, 0, tzinfo=module.timezone.utc),
    )
    module.frappe.get_doc = lambda *_args: reply
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="raven-bot-a"))
    monkeypatch.setattr(module, "_service_json", lambda *_args, **_kwargs: {"state": "none", "citations": []})
    monkeypatch.setattr(module, "_reply_is_within_citation_receipt_grace", lambda _reply: False)

    assert module.library_citations_for_reply("thread-a", "reply-a") == {"state": "none", "citations": []}


def test_reply_citation_receipt_grace_is_bounded_and_requires_a_real_timestamp(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    now = module.datetime(2026, 10, 1, 17, 0, tzinfo=module.timezone.utc)

    assert module._reply_is_within_citation_receipt_grace(
        types.SimpleNamespace(creation=now - module.timedelta(seconds=5)), now=now
    ) is True
    assert module._reply_is_within_citation_receipt_grace(
        types.SimpleNamespace(creation=now - module.timedelta(seconds=6)), now=now
    ) is False
    assert module._reply_is_within_citation_receipt_grace(types.SimpleNamespace(creation="not-a-date"), now=now) is False


def test_library_citations_for_reply_denies_foreign_or_nonbot_before_s2s(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    module.frappe.get_doc = lambda *_args: types.SimpleNamespace(channel_id="thread-a", is_bot_message=True, bot="foreign-bot")
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="raven-bot-a"))
    monkeypatch.setattr(module, "_service_json", lambda *_args, **_kwargs: pytest.fail("foreign reply must not reach S2S"))

    with pytest.raises(PermissionError, match="assistant reply"):
        module.library_citations_for_reply("thread-a", "reply-foreign")


def test_library_citation_capability_is_local_and_never_queries_the_api(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: "student-a")
    monkeypatch.setattr(module, "_authorized_thread_bot", lambda *_args: object())
    monkeypatch.setattr(module, "_service_json", lambda *_args, **_kwargs: pytest.fail("capability must remain local"))

    assert module.library_citation_capability("thread-a") == {"managed": True}


def test_library_citation_capability_hides_unmanaged_channels(monkeypatch):
    module = _events(monkeypatch, user="student-a")
    monkeypatch.setattr(module, "_session_owner_for_thread", lambda _channel: (_ for _ in ()).throw(PermissionError("denied")))

    assert module.library_citation_capability("ordinary-channel") == {"managed": False}


def test_clarification_reply_metadata_is_distinct(monkeypatch):
    module=_events(monkeypatch,user='student')
    metadata={'outcome':'clarification','finish_reason':None,'fallback_status':'clarification'}
    assert module._safe_terminal_answer_metadata(metadata) == metadata
    assert module._safe_terminal_answer_metadata(metadata|{'fallback_status':'no_context'}) is None


def test_visual_metadata_is_service_model_only_and_legacy_unchanged(monkeypatch):
    module = _events(monkeypatch, user='student')
    legacy = {'outcome': 'model', 'finish_reason': 'stop', 'fallback_status': 'none'}
    assert module._safe_terminal_answer_metadata(legacy) == legacy
    visual = legacy | {'observation_kind': 'visual_observation'}
    assert module._safe_terminal_answer_metadata(visual) == visual
    assert module._safe_terminal_answer_metadata(legacy | {'observation_kind': 'diagnosis'}) is None
    for kind in ('clarification', 'no_context'):
        assert module._safe_terminal_answer_metadata({'outcome': kind, 'finish_reason': None, 'fallback_status': kind, 'observation_kind': 'visual_observation'}) is None


# ---------------------------------------------------------------------------
# M5.3 (decision ق-ت): ``outside_sources`` from the API, projected for the
# frozen Raven UI (``asSafeTerminalAnswer`` in patches 0005/0007).
# ---------------------------------------------------------------------------


def _frozen_ui_safe_terminal(value) -> bool:
    """Python mirror of ``asSafeTerminalAnswer`` in patch 0007 (``null`` = rejected)."""
    if not isinstance(value, dict) or len(value) not in {3, 4} or set(value) - {
        "outcome", "finish_reason", "fallback_status", "observation_kind",
    }:
        return False
    outcome, finish, fallback = value.get("outcome"), value.get("finish_reason"), value.get("fallback_status")
    observation = value.get("observation_kind")
    if observation is not None and (observation != "visual_observation" or outcome != "model"):
        return False
    if outcome in {"no_context", "clarification"} and finish is None and fallback == outcome:
        return True
    return (
        outcome == "model"
        and finish in {"stop", "length", "content_filter", "unknown"}
        and fallback in {"none", "reranker_fallback", "rewrite_fallback"}
    )


def test_the_frozen_ui_terminal_mirror_still_matches_patch_0007() -> None:
    patch = next((Path(__file__).resolve().parents[4] / "infrastructure/raven_frontend/patches").glob("0007-*.patch"))
    lines = patch.read_text(encoding="utf-8").splitlines()
    for line in (
        "+    if ((outcome === \"no_context\" || outcome === \"clarification\") && finishReason === null "
        "&& fallbackStatus === outcome) {",
        "     if (outcome === \"model\"",
        "         && (finishReason === \"stop\" || finishReason === \"length\" || finishReason === \"content_filter\" "
        "|| finishReason === \"unknown\")",
        "         && (fallbackStatus === \"none\" || fallbackStatus === \"reranker_fallback\" "
        "|| fallbackStatus === \"rewrite_fallback\")) {",
    ):
        assert line in lines, line
    assert not _frozen_ui_safe_terminal({"outcome": "outside_sources", "finish_reason": "stop", "fallback_status": "none"})


@pytest.mark.parametrize("api,projected", [
    (
        {"outcome": "outside_sources", "finish_reason": "length", "fallback_status": "none"},
        {"outcome": "model", "finish_reason": "length", "fallback_status": "none"},
    ),
    (
        {"outcome": "outside_sources", "finish_reason": "stop", "fallback_status": "no_context"},
        {"outcome": "model", "finish_reason": "stop", "fallback_status": "none"},
    ),
    (
        {"outcome": "outside_sources", "finish_reason": "unknown", "fallback_status": "reranker_fallback"},
        {"outcome": "model", "finish_reason": "unknown", "fallback_status": "reranker_fallback"},
    ),
])
def test_outside_sources_terminal_is_projected_for_the_frozen_ui(monkeypatch: pytest.MonkeyPatch, api, projected) -> None:
    events = _events(monkeypatch, user="student-a@example.invalid")
    assert events._safe_terminal_answer_metadata(api) == projected
    assert _frozen_ui_safe_terminal(projected)

    # handoff_status
    source = types.SimpleNamespace(
        rag_chat_handoff_state="delivered", rag_chat_job_id="job-a", rag_chat_handoff_attempts=1,
        rag_chat_source_revision=1, text="student question",
    )
    monkeypatch.setattr(events, "_session_owner_for_thread", lambda _channel: "student-a@example.invalid")
    monkeypatch.setattr(events.frappe, "get_doc", lambda *_args: source, raising=False)
    monkeypatch.setattr(events, "_verify_question", lambda *_args: True)
    monkeypatch.setattr(events, "_text", lambda _source: "student question")
    monkeypatch.setattr(events, "_valid_source_revision", lambda value: value)
    monkeypatch.setattr(events, "_service_json", lambda *_args, **_kwargs: {
        "job_id": "job-a", "status": "delivered", "updated_at": "2026-10-12T12:00:00Z", "terminal": api,
    })
    assert events.handoff_status("thread-a", "question-a")["terminal"] == projected

    # answer_completion_for_reply
    reply = types.SimpleNamespace(channel_id="thread-a", is_bot_message=True, bot="bot-a", creation=None)
    monkeypatch.setattr(events, "_authorized_thread_bot", lambda *_args: types.SimpleNamespace(raven_user="bot-a"))
    monkeypatch.setattr(events.frappe, "get_doc", lambda *_args: reply, raising=False)
    monkeypatch.setattr(events, "_service_json", lambda *_args, **_kwargs: {"state": "available", "terminal": api})
    assert events.answer_completion_for_reply("thread-a", "reply-a") == {"state": "available", "terminal": projected}


@pytest.mark.parametrize("broken", [
    {"finish_reason": None},
    {"finish_reason": "provider-debug"},
    {"fallback_status": "clarification"},
    {"observation_kind": "visual_observation"},
    {"prompt": "secret"},
])
def test_a_broken_outside_sources_terminal_is_dropped(monkeypatch: pytest.MonkeyPatch, broken) -> None:
    events = _events(monkeypatch, user="student-a@example.invalid")
    valid = {"outcome": "outside_sources", "finish_reason": "stop", "fallback_status": "none"}
    assert events._safe_terminal_answer_metadata(valid) is not None
    assert events._safe_terminal_answer_metadata(valid | broken) is None


@pytest.mark.parametrize("enabled", [None, 0, False, ""])
def test_the_reconcile_cron_returns_at_once_while_the_bridge_is_off(
    monkeypatch: pytest.MonkeyPatch, enabled: object
) -> None:
    """A disabled bridge (or one ``after_migrate`` switched off) never raises
    every five minutes and never reads Raven messages or enqueues a job."""

    events = _events(monkeypatch, user="Administrator")
    if enabled is not None:
        events.frappe.conf["raven_chat_bridge_enabled"] = enabled

    def _must_not_run(*_args, **_kwargs):
        raise AssertionError("a disabled bridge must not touch the schema, messages or queue")

    monkeypatch.setattr(events, "require_message_handoff_custom_fields", _must_not_run)
    events.frappe.get_all = _must_not_run
    events.frappe.enqueue = _must_not_run

    assert events.reconcile_pending_handoffs() is None


def test_the_reconcile_cron_still_fails_closed_on_missing_fields_while_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = _events(monkeypatch, user="Administrator")
    events.frappe.conf["raven_chat_bridge_enabled"] = 1

    def _missing() -> None:
        raise ValueError("Raven Message rag_chat_handoff_state field is missing or invalid")

    monkeypatch.setattr(events, "require_message_handoff_custom_fields", _missing)

    with pytest.raises(ValueError, match="missing or invalid"):
        events.reconcile_pending_handoffs()
