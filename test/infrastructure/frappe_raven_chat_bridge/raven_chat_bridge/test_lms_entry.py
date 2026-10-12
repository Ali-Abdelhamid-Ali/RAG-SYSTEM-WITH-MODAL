"""LMS-only assistant entry tests without a Frappe site."""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


def _lms_entry(monkeypatch: pytest.MonkeyPatch, *, user: str, config: dict[str, object], student: bool):
    for module_name in tuple(sys.modules):
        if module_name == "raven_chat_bridge" or module_name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = dict(config)
    frappe.session = types.SimpleNamespace(user=user)
    frappe.whitelist = lambda **_kwargs: lambda function: function
    frappe.PermissionError = PermissionError
    frappe.ValidationError = ValueError
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    module = importlib.import_module("raven_chat_bridge.lms_entry")
    monkeypatch.setattr(module, "has_configured_student_role", lambda candidate: student and candidate == user)
    return module


class _Response:
    mimetype = "text/html"

    def __init__(self, body: str) -> None:
        self.body = body
        self.set_calls: list[str] = []

    def get_data(self, *, as_text: bool) -> str:
        assert as_text is True
        return self.body

    def set_data(self, body: str) -> None:
        self.body = body
        self.set_calls.append(body)


def test_lms_path_normalizes_configured_prefix_and_uses_safe_default(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _lms_entry(
        monkeypatch, user="student@example.invalid", config={"raven_chat_bridge_enabled": True}, student=True
    )

    assert module._lms_path() == "/lms"
    module.frappe.conf["lms_path"] = "/course/lms/"
    assert module._lms_path() == "/course/lms"
    module.frappe.conf["lms_path"] = "///"
    assert module._lms_path() == "/lms"


def test_inject_lms_button_only_for_current_enabled_student_html(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _lms_entry(
        monkeypatch,
        user="student@example.invalid",
        config={"raven_chat_bridge_enabled": True, "lms_path": "lms"},
        student=True,
    )
    response = _Response("<html><body><main>LMS</main></body></html>")

    module.inject_lms_assistant_button(response, types.SimpleNamespace(path="/lms/course-1"))

    assert len(response.set_calls) == 1
    assert response.body.count('id="raven-student-assistant"') == 1
    assert response.body.index("raven-student-assistant") < response.body.index("</body>")

    module.inject_lms_assistant_button(response, types.SimpleNamespace(path="/lms/course-1"))
    assert len(response.set_calls) == 1


@pytest.mark.parametrize(
    ("path", "mimetype", "user", "enabled", "student"),
    [
        ("/raven", "text/html", "student@example.invalid", True, True),
        ("/lms", "application/json", "student@example.invalid", True, True),
        ("/lms", "text/html", "Guest", True, True),
        ("/lms", "text/html", "Administrator", True, True),
        ("/lms", "text/html", "student@example.invalid", False, True),
        ("/lms", "text/html", "student@example.invalid", True, False),
    ],
)
def test_inject_lms_button_denies_non_lms_non_html_or_ineligible_sessions(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    mimetype: str,
    user: str,
    enabled: bool,
    student: bool,
) -> None:
    module = _lms_entry(
        monkeypatch,
        user=user,
        config={"raven_chat_bridge_enabled": enabled, "lms_path": "lms"},
        student=student,
    )
    response = _Response("<html><body>LMS</body></html>")
    response.mimetype = mimetype

    module.inject_lms_assistant_button(response, types.SimpleNamespace(path=path))

    assert response.set_calls == []
    assert "raven-student-assistant" not in response.body


# --- M13 T16: the button sends the course page's course ----------------------


def test_the_button_reads_the_course_from_the_configured_lms_courses_path(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _lms_entry(
        monkeypatch,
        user="student@example.invalid",
        config={"raven_chat_bridge_enabled": True, "lms_path": "/course/lms/"},
        student=True,
    )
    response = _Response("<html><body>LMS</body></html>")

    module.inject_lms_assistant_button(response, types.SimpleNamespace(path="/course/lms/courses/anatomy-101"))

    assert "__LMS_PATH__" not in response.body
    assert 'const coursesPrefix = "/course/lms" + "/courses/";' in response.body
    # The name is read from the address at click time and posted as the
    # ``course`` argument of ``open_assistant``; nothing else is sent.
    assert 'form.set("course", course)' in response.body
    assert "raven_chat_bridge.lms_entry.open_assistant" in response.body
    assert "decodeURIComponent(segment)" in response.body


def test_a_hostile_lms_path_cannot_close_the_script(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _lms_entry(
        monkeypatch, user="student@example.invalid", config={"raven_chat_bridge_enabled": True}, student=True
    )

    html = module._button_html('/x</script><script>alert("&")')

    assert html.count("</script>") == 1 and html.count("<script>") == 1
    assert '"/x\\u003c/script\\u003e\\u003cscript\\u003ealert(\\"\\u0026\\")"' in html


def _require_node() -> str:
    """``node``, or a skip -- a failure when ``RAVEN_REQUIRE_NODE_TESTS=1``.

    The script tests are the only ones that run the injected JavaScript;
    the rest only look for substrings.  CI sets the variable (like
    ``NON_RAG_MARIADB_REQUIRED``) so they can never be skipped unnoticed.
    """

    node = shutil.which("node")
    if node is None:
        if os.environ.get("RAVEN_REQUIRE_NODE_TESTS") == "1":
            pytest.fail("node is not installed but RAVEN_REQUIRE_NODE_TESTS=1 requires the script tests to run")
        pytest.skip("node is not installed (set RAVEN_REQUIRE_NODE_TESTS=1 to make this a failure)")
    return node


def test_a_missing_node_fails_when_the_script_tests_are_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setenv("RAVEN_REQUIRE_NODE_TESTS", "1")
    with pytest.raises(pytest.fail.Exception):
        _require_node()
    monkeypatch.delenv("RAVEN_REQUIRE_NODE_TESTS")
    with pytest.raises(pytest.skip.Exception):
        _require_node()


@pytest.mark.parametrize(
    ("pathname", "sent"),
    [
        ("/lms/courses/anatomy-101", "course=anatomy-101"),
        ("/lms/courses/anatomy-101/learn/1-1", "course=anatomy-101"),
        ("/lms/courses/%D8%B9%D9%84%D9%85", "course=%D8%B9%D9%84%D9%85"),
        ("/lms/courses/%E0%A4%A", ""),  # a malformed escape sends no course
        ("/lms/courses/%20padded", ""),
        ("/lms/courses/" + "a" * 141, ""),
        ("/lms", ""),
        ("/lms/coursesx/anatomy", ""),
    ],
)
def test_the_click_posts_the_current_course_page_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pathname: str, sent: str
) -> None:
    """Runs the injected script itself (node, a stub DOM, no network)."""

    node = _require_node()
    module = _lms_entry(
        monkeypatch, user="student@example.invalid", config={"raven_chat_bridge_enabled": True}, student=True
    )
    script = module._button_html("/lms").split("<script>", 1)[1].split("</script>", 1)[0]
    harness = tmp_path / "harness.js"
    harness.write_text(
        "let handler; const sent = [];\n"
        "const button = {dataset: {}, style: {}, addEventListener: (_e, fn) => { handler = fn; }};\n"
        "global.document = {getElementById: (id) => id === 'raven-student-assistant' ? button : {style: {}}};\n"
        f"global.window = {{location: {{pathname: {json.dumps(pathname)}, assign: (p) => sent.push(p)}}}};\n"
        "global.fetch = async (url, init) => { sent.push(url, init.body.toString());\n"
        "  return {ok: true, json: async () => ({message: {raven_path: '/raven/dm-channel/dm-1'}})}; };\n"
        + script
        + "\nhandler().then(() => process.stdout.write(JSON.stringify(sent)));\n",
        encoding="utf-8",
    )
    result = subprocess.run([node, str(harness)], capture_output=True, text=True, timeout=30, check=True)

    assert json.loads(result.stdout) == [
        "/api/method/raven_chat_bridge.lms_entry.open_assistant", sent, "/raven/dm-channel/dm-1",
    ]


# --- M13 T16: open_assistant chooses the LMS course for the student's DM -----

STUDENT = "student@example.invalid"
OPENED = {
    "bot_name": "bot-1",
    "raven_user": "raven-bot-1",
    "parent_channel_id": "dm-student-1",
    "raven_path": "/raven/dm-channel/dm-student-1",
}


def _assistant(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enrolled: list[str] | Exception = ("anatomy-101",),
    api=None,
    clear: Exception | None = None,
):
    """``api`` is the PUT's failure: an exception, or ``status`` for the
    module's own ``RavenChatServiceRejected(status)`` (an int)."""

    module = _lms_entry(monkeypatch, user=STUDENT, config={"raven_chat_bridge_enabled": True}, student=True)
    if isinstance(api, int):
        api = module.RavenChatServiceRejected(api)
    calls: dict[str, list] = {"opened": [], "enrolment": [], "api": [], "logged": []}

    def ensure_assistant() -> dict[str, str]:
        calls["opened"].append(module.frappe.session.user)
        return dict(OPENED)

    def enrolment(user: str, *, limit: int) -> tuple[list[str], int]:
        # The real ``lms_read.enrolled_live_lms_courses`` shape: (names, dropped rows).
        calls["enrolment"].append((user, limit))
        if isinstance(enrolled, Exception):
            raise enrolled
        return list(enrolled), 0

    def chat_json(method: str, **kwargs) -> dict:
        calls["api"].append((method, kwargs))
        failure = api if method == "put" else clear
        if failure is not None:
            raise failure
        return {"status": "selected" if method == "put" else "cleared"}

    module.frappe.log_error = lambda **kwargs: calls["logged"].append(kwargs)
    monkeypatch.setattr(module, "ensure_assistant", ensure_assistant)
    monkeypatch.setattr(module, "enrolled_live_lms_courses", enrolment)
    monkeypatch.setattr(module, "_canonical_chat_json", chat_json)
    return module, calls


#: The signed DELETE that makes the DM forget an earlier course: for the
#: session's student and the DM ``ensure_assistant`` returned, short timeout.
CLEARED = ("delete", {
    "user": STUDENT, "channel_id": "dm-student-1", "suffix": "/library-selection", "timeout": (2, 3),
})
SELECTED = ("put", {
    "user": STUDENT, "channel_id": "dm-student-1",
    "suffix": "/library-selection", "payload": {"lms_course": "anatomy-101"}, "timeout": (2, 3),
})


def test_without_a_course_the_dm_opens_and_forgets_an_earlier_course(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review fix: the DM's course was never cleared, so every new thread inherited it."""

    module, calls = _assistant(monkeypatch)

    for course in (None, ""):
        assert module.open_assistant(course=course) == {**OPENED, "library_selection": "cleared"}
    assert calls["opened"] == [STUDENT, STUDENT]
    assert calls["enrolment"] == []
    assert calls["api"] == [CLEARED, CLEARED]
    assert calls["logged"] == []


def test_an_enrolled_course_is_chosen_for_the_dm_just_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    module, calls = _assistant(monkeypatch)

    result = module.open_assistant(course="anatomy-101")

    assert result == {**OPENED, "library_selection": "selected"}
    assert calls["enrolment"] == [(STUDENT, 512)]
    # The signed chat-metadata PUT, for the session's student and the DM
    # ``ensure_assistant`` returned -- never a browser-supplied owner or channel.
    assert calls["api"] == [SELECTED]


def test_the_course_calls_use_a_short_timeout_not_the_acceptance_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review fix: the calls run inside the click and must not hold the Frappe worker."""

    module, _calls = _assistant(monkeypatch)

    assert module.PRESELECTION_TIMEOUT == (2, 3)
    assert sum(module.PRESELECTION_TIMEOUT) < 10


def test_a_course_the_student_is_not_enrolled_in_is_never_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    module, calls = _assistant(monkeypatch, enrolled=["physiology"])

    result = module.open_assistant(course="anatomy-101")

    assert result == {**OPENED, "library_selection": "not_enrolled"}
    # The course itself is never sent; only the DM's earlier choice is cleared.
    assert calls["api"] == [CLEARED]


@pytest.mark.parametrize("status", [403, 409])
def test_a_course_the_api_does_not_offer_yet_is_not_an_error(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    """Review fix: an enrolled course not yet imported or indexed filled the Error Log."""

    module, calls = _assistant(monkeypatch, api=status)

    result = module.open_assistant(course="anatomy-101")

    assert result == {**OPENED, "library_selection": "not_selectable"}
    assert calls["logged"] == []
    assert calls["api"] == [SELECTED, CLEARED]


@pytest.mark.parametrize("failure", ["enrolment", "rejected", "unreachable"])
def test_a_failed_preselection_still_opens_the_dm(monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    api = {
        "enrolment": None,
        "rejected": 500,
        "unreachable": ValueError("Raven chat service is unavailable"),
    }[failure]
    module, calls = _assistant(
        monkeypatch,
        enrolled=ValueError("LMS unavailable") if failure == "enrolment" else ["anatomy-101"],
        api=api,
    )

    result = module.open_assistant(course="anatomy-101")

    assert result == {**OPENED, "library_selection": "unavailable"}
    assert len(calls["logged"]) == 1, "the failure is logged for the operator"
    assert "anatomy" not in str(calls["logged"]) and STUDENT not in str(calls["logged"])
    # The earlier course is cleared while the API answers; an unreachable API
    # is not asked a second time inside the student's click.
    assert calls["api"] == {
        "enrolment": [CLEARED], "rejected": [SELECTED, CLEARED], "unreachable": [SELECTED],
    }[failure]


def test_a_failed_clear_still_opens_the_dm(monkeypatch: pytest.MonkeyPatch) -> None:
    module, calls = _assistant(monkeypatch, clear=ValueError("Raven chat service is unavailable"))

    assert module.open_assistant(course=None) == {**OPENED, "library_selection": "cleared"}
    assert calls["opened"] == [STUDENT]
    assert [entry["title"] for entry in calls["logged"]] == ["Raven assistant course preselection clear failed"]


@pytest.mark.parametrize(
    "course",
    [" anatomy", "anatomy ", "a" * 141, "ana\ntomy", "ana\ttomy", "ana\x85tomy", "ana\x7ftomy",
     "ana\u200btomy", "ana\u202etomy", "\ufeffanatomy", 101, ["anatomy"]],
)
def test_a_malformed_course_opens_the_dm_with_no_course(monkeypatch: pytest.MonkeyPatch, course) -> None:
    """Review fix: a malformed name from the address used to stop the DM from opening."""

    module, calls = _assistant(monkeypatch)

    assert module.open_assistant(course=course) == {**OPENED, "library_selection": "invalid"}
    assert calls["opened"] == [STUDENT]
    # Never looked up, never sent; the DM's earlier choice is cleared.
    assert calls["enrolment"] == [] and calls["api"] == [CLEARED]
    assert calls["logged"] == []


def test_the_bridge_course_name_rule_is_the_lms_contract_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """The API refuses (422) exactly the names the bridge treats as malformed."""

    from scr.integrations import lms_contract

    module = _lms_entry(monkeypatch, user=STUDENT, config={"raven_chat_bridge_enabled": True}, student=True)
    lms_read = sys.modules["raven_chat_bridge.lms_read"]
    assert lms_read._TEXT_PATTERN == lms_contract._TEXT_PATTERN
    assert module.MAX_LMS_COURSE_NAME_LENGTH == lms_read.MAX_LMS_NAME_LENGTH == lms_contract.MAX_LMS_NAME_LENGTH


def test_a_refused_assistant_is_not_turned_into_a_course_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    module, calls = _assistant(monkeypatch)

    def refused() -> dict[str, str]:
        raise module.frappe.PermissionError("Only students may provision this Raven bot")

    monkeypatch.setattr(module, "ensure_assistant", refused)
    with pytest.raises(module.frappe.PermissionError):
        module.open_assistant(course="anatomy-101")
    assert calls["enrolment"] == [] and calls["api"] == []


def test_open_assistant_is_a_post_only_whitelisted_method(monkeypatch: pytest.MonkeyPatch) -> None:
    for module_name in tuple(sys.modules):
        if module_name == "raven_chat_bridge" or module_name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, module_name, raising=False)
    whitelisted: list[dict] = []
    frappe = types.ModuleType("frappe")
    frappe.conf = {}

    def whitelist(**kwargs):
        def register(function):
            whitelisted.append({"name": function.__name__, **kwargs})
            return function
        return register

    frappe.whitelist = whitelist
    frappe.PermissionError = PermissionError
    frappe.ValidationError = ValueError
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    importlib.import_module("raven_chat_bridge.lms_entry")

    assert {"name": "open_assistant", "methods": ["POST"]} in whitelisted


def test_the_signed_client_honours_a_short_timeout_and_reports_the_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """``events._service_json``: the course calls never wait the acceptance budget."""

    module = _lms_entry(monkeypatch, user=STUDENT, config={"raven_chat_bridge_enabled": True}, student=True)
    events = sys.modules["raven_chat_bridge.events"]
    sent: list[dict] = []

    class _Response:
        def __init__(self, status: int) -> None:
            self.status_code = status

        def json(self) -> dict:
            return {"status": "cleared"}

    statuses = iter([200, 409])

    def delete(url: str, **kwargs):
        sent.append({"url": url, **kwargs})
        return _Response(next(statuses))

    monkeypatch.setattr(events, "_service_url", lambda: "https://rag-chat.example.invalid")
    monkeypatch.setattr(events, "_outbound_headers", lambda **_kwargs: {"X-Signed": "test"})
    monkeypatch.setattr(events, "_raven_site", lambda: "lms.example.invalid")
    monkeypatch.setattr(events.requests, "delete", delete, raising=False)
    monkeypatch.setattr(events, "_acceptance_timeout", lambda: pytest.fail("the acceptance budget was used"))

    assert module._canonical_chat_json(
        "delete", user=STUDENT, channel_id="dm-student-1", suffix="/library-selection",
        timeout=module.PRESELECTION_TIMEOUT,
    ) == {"status": "cleared"}
    assert sent[0]["timeout"] == (2, 3)
    assert sent[0]["url"].endswith("/library-selection")
    with pytest.raises(events.RavenChatServiceRejected) as raised:
        module._canonical_chat_json(
            "delete", user=STUDENT, channel_id="dm-student-1", suffix="/library-selection",
            timeout=module.PRESELECTION_TIMEOUT,
        )
    assert raised.value.status_code == 409
    # Still the ValidationError every other caller handles.
    assert isinstance(raised.value, events.frappe.ValidationError)
