"""The bench probe: composer-faithful send, counts-only status, stdlib-only module level."""

from __future__ import annotations

import ast
import html
import hashlib
import io
import json
import re
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from tools.student_simulation import bench_probe

QUESTION = "SECRET-QUESTION-MARKER: what are the signs of myopia?"
ANSWER = "<p>ANSWER-MARKER first [S1] then [S2], again [S1] and [S12x] and [S] </p>"


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the bench probe must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)


class _Utils:
    @staticmethod
    def strip_html_tags(value: str) -> str:
        return re.sub(r"<[^>]+>", "", value)

    @staticmethod
    def escape_html(value: str) -> str:
        return html.escape(value)


class _Db:
    def __init__(self, frappe: "FakeFrappe") -> None:
        self.frappe = frappe
        self.commits = 0
        #: ``tabUser.enabled`` of every existing user.
        self.enabled = 1

    def get_value(self, doctype, name, fields, as_dict=False):
        if doctype == "Raven Channel" and fields == "rag_library_chat_selection_json":
            return json.dumps({"courses": [{"course_ref": "c1"}, {"course_ref": "c2"}]}) if name == "parent1" else None
        if doctype == "User" and fields == "enabled":
            return self.enabled
        if doctype == "Raven Message":
            return {"channel_id": "parent1", "rag_chat_handoff_state": "accepted", "rag_chat_job_id": "job-1",
                    "rag_chat_handoff_channel_id": "thread1", "rag_chat_handoff_attempts": 1}
        if doctype == "Raven Channel" and fields == "is_ai_thread":
            return 1
        return None

    def exists(self, doctype, name):
        return (doctype, name) in {("User", "s@example.invalid"), ("Raven Channel", "parent1")}

    def sql(self, query, values, as_dict=False):
        # Only the thread's *bot* replies, oldest first and bounded: the student's own
        # message in the same thread must never be counted as a reply.
        normalized = " ".join(query.split()).lower()
        assert "where channel_id=%s and is_bot_message=1" in normalized
        assert normalized.endswith("order by creation limit %s")
        assert values == ("thread1", bench_probe.MAX_BOT_REPLIES) and as_dict is True
        return [{"name": "reply-1", "creation": datetime(2026, 10, 12, 9, 0, 5), "text": ANSWER},
                {"name": "reply-2", "creation": datetime(2026, 10, 12, 9, 1, 5), "text": "<p>مرحبا بك</p>"}]

    def commit(self) -> None:
        self.commits += 1
        self.frappe.calls.append("commit")


class FakeFrappe:
    utils = _Utils()

    def __init__(self) -> None:
        self.calls: list = []
        self.db = _Db(self)
        self.user = None

    def init(self, *, site, sites_path):
        self.calls.append(("init", site, sites_path))

    def connect(self):
        self.calls.append("connect")

    def destroy(self):
        self.calls.append("destroy")

    def set_user(self, user):
        self.user = user
        self.calls.append(("set_user", user))

    def get_attr(self, path):
        def prepare(*, channel_id, client_id, courses):
            self.calls.append(("prepare", self.user, channel_id, client_id, json.loads(courses)))
            return {"selection_token": "token-123"}

        def send(*, channel_id, content, files, client_id, library_selection_token):
            self.calls.append(("send", self.user, channel_id, content, files, client_id, library_selection_token))
            return [{"name": "srcmsg0001"}]

        return {bench_probe.PREPARE: prepare, bench_probe.SEND: send}[path]


def _run(command: str, request: dict, frappe=None) -> tuple[int, str, FakeFrappe]:
    frappe = frappe or FakeFrappe()
    out = io.StringIO()
    code = bench_probe.main([command], frappe=frappe, stdin=io.StringIO(json.dumps(request)), stdout=out)
    return code, out.getvalue(), frappe


def test_ask_prepares_a_selection_then_sends_with_its_token_as_the_student() -> None:
    code, out, frappe = _run("ask", {"site": "raven.localhost", "owner_user_id": "s@example.invalid",
                                     "channel_id": "parent1", "selection_channel_id": "parent1", "question": QUESTION})
    assert code == 0
    result = json.loads(out)
    assert set(result) == {"sent_at_utc", "client_id", "source_message_id"}
    assert result["source_message_id"] == "srcmsg0001" and result["sent_at_utc"].endswith("Z")
    steps = [call for call in frappe.calls if isinstance(call, tuple) and call[0] in {"set_user", "prepare", "send"}]
    assert [step[0] for step in steps] == ["set_user", "prepare", "send"]
    _, user, channel, client_id, courses = steps[1]
    assert user == "s@example.invalid" and channel == "parent1" and courses == [{"course_ref": "c1"}, {"course_ref": "c2"}]
    _, user, channel, content, files, sent_client, token = steps[2]
    assert (user, channel, files, sent_client, token) == ("s@example.invalid", "parent1", [], client_id, "token-123")
    assert content == f"<p>{html.escape(QUESTION)}</p>"
    assert frappe.calls.index("commit") > frappe.calls.index(steps[1]) and frappe.calls[-1] == "destroy"
    assert "SECRET-QUESTION-MARKER" not in out and result["client_id"] == client_id


def test_status_emits_counts_only_never_the_reply_text() -> None:
    code, out, _frappe = _run("status", {"site": "raven.localhost", "source_message_id": "srcmsg0001"})
    assert code == 0
    assert "ANSWER-MARKER" not in out and "مرحبا" not in out
    result = json.loads(out)
    assert set(result) == {"handoff_state", "job_id", "attempts", "thread", "bot_replies"}
    assert (result["handoff_state"], result["job_id"], result["attempts"], result["thread"]) == ("accepted", "job-1", 1, "thread1")
    first, second = result["bot_replies"]
    assert set(first) == {"name", "creation_utc", "chars", "arabic_letters", "latin_letters", "cite_markers_total",
                          "cite_labels", "reply_text_contract", "reply_text_complete",
                          "reply_text_sha256", "reply_text_utf8_bytes"}
    assert first["cite_markers_total"] == 3 and first["cite_labels"] == [1, 2]
    assert first["creation_utc"] == "2026-10-12T09:00:05.000000Z" and first["arabic_letters"] == 0
    assert second["arabic_letters"] == 7 and second["latin_letters"] == 0 and second["cite_labels"] == []


class _RootedThreadDb(_Db):
    """A handoff row without the handoff channel field: the AI thread is found by its root message."""

    def __init__(self, frappe: "FakeFrappe", *, rooted: str | None, channel_is_thread: bool) -> None:
        super().__init__(frappe)
        self.rooted = rooted
        self.channel_is_thread = channel_is_thread

    def get_value(self, doctype, name, fields, as_dict=False):
        if doctype == "Raven Message":
            return {"channel_id": "parent1", "rag_chat_handoff_state": "accepted", "rag_chat_job_id": "job-1",
                    bench_probe.HANDOFF_CHANNEL_FIELD: None, "rag_chat_handoff_attempts": 1}
        if doctype == "Raven Channel" and fields == "name":
            assert name == {"channel_name": "srcmsg0001", "is_ai_thread": 1}
            return self.rooted
        if doctype == "Raven Channel" and fields == "is_ai_thread":
            return 1 if self.channel_is_thread else 0
        return super().get_value(doctype, name, fields, as_dict)

    def sql(self, query, values, as_dict=False):
        self.frappe.calls.append(("sql", values[0]))
        return []


@pytest.mark.parametrize(("rooted", "channel_is_thread", "expected"), [
    ("thread1", False, "thread1"),     # the AI thread rooted at the question
    (None, True, "parent1"),           # a follow-up asked inside the thread itself
    (None, False, None),               # no thread yet: no replies are read
])
def test_status_without_the_handoff_field_falls_back_to_the_rooted_thread(rooted, channel_is_thread, expected) -> None:
    frappe = FakeFrappe()
    frappe.db = _RootedThreadDb(frappe, rooted=rooted, channel_is_thread=channel_is_thread)
    code, out, _ = _run("status", {"site": "raven.localhost", "source_message_id": "srcmsg0001"}, frappe)
    assert code == 0
    assert json.loads(out)["thread"] == expected
    assert [call for call in frappe.calls if isinstance(call, tuple) and call[0] == "sql"] == (
        [("sql", expected)] if expected is not None else []
    )


def test_check_reports_booleans_and_a_course_count() -> None:
    code, out, _ = _run("check", {"site": "raven.localhost", "owner_user_id": "s@example.invalid",
                                  "parent_channel_id": "parent1"})
    assert code == 0 and json.loads(out) == {"student_ok": True, "parent_channel_ok": True, "selection_courses": 2}
    code, out, _ = _run("check", {"site": "raven.localhost", "owner_user_id": "x@example.invalid",
                                  "parent_channel_id": "nope"})
    assert json.loads(out) == {"student_ok": False, "parent_channel_ok": False, "selection_courses": 0}
    disabled = FakeFrappe()
    disabled.db.enabled = 0
    code, out, _ = _run("check", {"site": "raven.localhost", "owner_user_id": "s@example.invalid",
                                  "parent_channel_id": "parent1"}, disabled)
    assert code == 0 and json.loads(out) == {"student_ok": False, "parent_channel_ok": True, "selection_courses": 2}


def test_usage_and_failures_print_codes_only() -> None:
    out = io.StringIO()
    assert bench_probe.main(["deploy"], frappe=FakeFrappe(), stdin=io.StringIO("{}"), stdout=out) == 2
    assert json.loads(out.getvalue()) == {"ok": False, "code": "usage"}
    code, out, frappe = _run("ask", {"site": "university.edu", "question": QUESTION})
    assert code == 2 and json.loads(out) == {"ok": False, "code": "bad_request"} and frappe.calls == []
    code, out, frappe = _run("ask", {"site": "raven.localhost", "owner_user_id": "s@example.invalid",
                                     "channel_id": "parent1", "selection_channel_id": "missing", "question": QUESTION})
    assert code == 1 and json.loads(out) == {"ok": False, "code": "failed", "error_type": "ValueError"}
    assert frappe.calls[-1] == "destroy" and "SECRET" not in out


def test_the_source_compiles_and_imports_frappe_only_inside_main() -> None:
    source = bench_probe.__file__
    tree = ast.parse(open(source, encoding="utf-8").read())
    compile(tree, source, "exec")
    top_level = {
        alias.name.split(".")[0]
        for node in tree.body if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [ast.alias(node.module or "")])
    }
    assert top_level <= {"__future__", "datetime", "hashlib", "html", "json", "re", "sys", "uuid"}
    nested = [
        (function.name, alias.name)
        for function in ast.walk(tree) if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function) if isinstance(node, ast.Import)
        for alias in node.names
    ]
    assert nested == [("main", "frappe")]
    assert "scr" not in top_level and "tools" not in top_level


def _bridge_reply_contract():
    """Load just two pure AST functions, never import Frappe or execute module setup."""

    source = Path(__file__).resolve().parents[3] / "infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/events.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    names = {"_safe_raven_html", "_canonical_bridge_reply_text"}
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in functions} == names
    scope = {"escape": html.escape, "unescape": html.unescape, "re": re}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), "exec"), scope)
    return scope


@pytest.mark.parametrize("plain", [
    "  CANARY-ANSWER **bold** [S1]  ", "مرحبا 😀\nnext\r\nlast\rend",
    "<b>literal</b> & \"quotes\" 'single' &lt;", "", "\u00a0e\u0301 é\tline",
])
def test_reply_text_digest_matches_exact_bridge_renderer_decoder(plain) -> None:
    contract = _bridge_reply_contract()
    raw = contract["_safe_raven_html"](plain)
    decoded = contract["_canonical_bridge_reply_text"](raw)
    assert decoded == plain and bench_probe._canonical_bridge_reply_text(raw) == decoded
    evidence = bench_probe.reply_text_fingerprint(raw, "reply-1")
    assert evidence == {"reply_text_contract": "raven-bridge-reply-text/1", "reply_text_complete": True,
                        "reply_text_sha256": hashlib.sha256(plain.encode("utf-8")).hexdigest(),
                        "reply_text_utf8_bytes": len(plain.encode("utf-8"))}
    assert "CANARY-ANSWER" not in repr(evidence) + json.dumps(evidence)


@pytest.mark.parametrize("raw", [
    "<p>a<br>b</p>", "<p>a<br/>b<br />c<br\t/>d</p>", "<p>&lt;b&gt;&amp; &#10; &#x1f600;</p>",
    "<p>a\r\nb\rc</p>", "<p><b>nested</b></p>", "<p>a<BR>b</p>", "<p>a<>b</p>",
    " <p>a</p>", "<p>a</p>\n", "plain", None, 123,
])
def test_reply_text_decoder_does_not_expand_the_bridge_contract(raw) -> None:
    expected = _bridge_reply_contract()["_canonical_bridge_reply_text"](raw)
    assert bench_probe._canonical_bridge_reply_text(raw) == expected
    evidence = bench_probe.reply_text_fingerprint(raw, "reply-1")
    assert evidence["reply_text_complete"] is (expected is not None)
    if expected is None:
        assert evidence["reply_text_sha256"] is None and evidence["reply_text_utf8_bytes"] is None


@pytest.mark.parametrize(("raw", "reply_id"), [("<p>\ud800</p>", "reply-1"), ("<p>valid</p>", None),
                                               ("<p>valid</p>", "bad reply")])
def test_reply_text_invalid_utf8_or_missing_identity_is_incomplete(raw, reply_id) -> None:
    evidence = bench_probe.reply_text_fingerprint(raw, reply_id)
    assert evidence["reply_text_complete"] is False
    assert evidence["reply_text_sha256"] is None and evidence["reply_text_utf8_bytes"] is None


def test_reply_text_unsupported_html_preserves_existing_counts_without_digest() -> None:
    raw = "<p><b>CANARY-ANSWER</b> [S2]</p>"
    result = bench_probe.reply_counts(FakeFrappe(), {"name": "reply-1", "text": raw})
    assert result["chars"] == len("CANARY-ANSWER [S2]") and result["cite_labels"] == [2]
    assert result["reply_text_complete"] is False and result["reply_text_sha256"] is None
    assert "CANARY-ANSWER" not in repr(result) + json.dumps(result)
