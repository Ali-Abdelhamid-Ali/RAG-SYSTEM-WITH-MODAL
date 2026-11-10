"""``tools/dev/assistant_e2e.py``: the end-to-end check signs in like the app and reports PASS/FAIL rows."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tools.dev import assistant_e2e as e2e


def test_the_credentials_file_holds_email_and_password(tmp_path) -> None:
    path = tmp_path / "c"
    path.write_text("student@example.invalid:p:a:ss\n")
    assert e2e._credentials(path) == ("student@example.invalid", "p:a:ss")
    path.write_text("no-colon")
    with pytest.raises(SystemExit):
        e2e._credentials(path)


def test_the_token_comes_from_authorize_or_approve_with_pkce() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("oauth2.authorize"):
            return httpx.Response(200, text="<html>confirm</html>")  # not pre-approved: the approve step follows
        if path.endswith("oauth2.approve"):
            query = parse_qs(request.url.query.decode())
            seen["challenge"] = query["code_challenge"][0]
            return httpx.Response(302, headers={"location": f"{e2e.REDIRECT_URI}?code=abc&state={query['state'][0]}"})
        if path.endswith("oauth2.get_token"):
            form = parse_qs(request.content.decode())
            assert form["code"] == ["abc"] and form["client_id"] == [e2e.CLIENT_ID] and form["code_verifier"]
            return httpx.Response(200, json={"access_token": "token-1"})
        raise AssertionError(path)

    session = httpx.Client(transport=httpx.MockTransport(handler))
    assert e2e.mobile_token(session, "https://site.invalid") == "token-1"
    assert seen["challenge"]


def test_a_missing_code_stops_the_run() -> None:
    session = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text="login")))
    with pytest.raises(SystemExit, match="no code"):
        e2e.mobile_token(session, "https://site.invalid")


def test_the_report_passes_only_when_every_row_passes(capsys) -> None:
    report = e2e.Report()
    report.check("one", True)
    assert report.passed
    report.check("two", False, "HTTP 500")
    assert not report.passed
    out = capsys.readouterr().out
    assert "PASS  one" in out and "FAIL  two  HTTP 500" in out


def test_the_origin_is_an_http_url_without_query() -> None:
    assert e2e._origin("https://a.invalid/assistant-api/", "--api") == "https://a.invalid/assistant-api"
    with pytest.raises(SystemExit):
        e2e._origin("https://a.invalid/?x=1", "--api")
    assert urlsplit(e2e._origin("http://127.0.0.1:18080", "--api")).port == 18080


def test_the_generated_images_are_valid_png_and_dicom() -> None:
    assert e2e._png(10).startswith(b"\x89PNG")
    assert e2e._dicom()[128:132] == b"DICM"


# -- plan 1.8 (2026-11-10): one pacer for both channels, and the limit's refusal as its own result ----


class _FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


class _LoggedPacer:
    """The real pacer on a fake clock, logging each wait between the requests it paces."""

    def __init__(self, log: list[str], time_: _FakeTime, *, limit: int = 10) -> None:
        self._log, self._time = log, time_
        self._pacer = e2e._Pacer(limit=limit, window_seconds=300, margin_seconds=2, clock=time_.clock, sleep=time_.sleep)

    def wait(self) -> float:
        waited = self._pacer.wait()
        self._log.append(f"wait:{waited:g}")
        return waited


_COURSE, _TITLE = "c1", "Course One"
_NOTICE = e2e.limit_notice(10, 300)


def _mobile_answers_429(log: list[str], monkeypatch) -> e2e.Mobile:
    """A mobile API that refuses every counted question with 429 and answers the rest of the walk."""

    def envelope(status: int, data: dict, **headers: str) -> httpx.Response:
        return httpx.Response(status, json={"message": {"data": data}}, headers=headers)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/status"):
            return envelope(200, {"assistant_grounded": True})
        if path.endswith("/courses"):
            return envelope(200, {"courses": [{"course": _COURSE, "title": _TITLE, "chapter_count": 1}]})
        if path.endswith(f"/courses/{_COURSE}/lessons"):
            return envelope(200, {"chapters": [{"chapter_number": 1, "lessons": [{"lesson": "L1", "has_material": True}]}]})
        if path.endswith("/ask"):
            try:
                refusal_check = json.loads(request.content).get("question") == "e2e"
            except ValueError:  # multipart (images): the question is a form field
                refusal_check = b"\r\n\r\ne2e\r\n" in request.content
            if refusal_check:  # the 403/417 checks: refused before any job, not a question
                log.append("ask:refusal-check")
                return httpx.Response(417, json={"exc_type": "ValidationError"})
            log.append("ask:question")
            return httpx.Response(429, json={"exc_type": "TooManyRequestsError"}, headers={"Retry-After": "42"})
        if path.endswith("/files") and request.method == "POST":
            return httpx.Response(417, json={"exc_type": "ValidationError"})
        return httpx.Response(404, json={"exc_type": "DoesNotExistError"})

    monkeypatch.setattr(e2e.httpx, "get", lambda *args, **kwargs: httpx.Response(
        401, json={"exc_type": "AuthenticationError"}))
    mobile = e2e.Mobile("https://api.invalid", "token")
    mobile.client = httpx.Client(transport=httpx.MockTransport(handler))
    return mobile


def _raven(log: list[str], *, question_reply: str, json_in_page: bool = True) -> httpx.Client:
    """A Raven that answers each command, and each question with ``answer`` or the limit's ``notice``."""

    rows: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "raven.api.raven_channel.create_direct_message_channel":
            return httpx.Response(200, json={"message": "dm"})
        if method == "raven.api.threads.create_thread":
            return httpx.Response(200, json={"message": {"thread_id": "thread"}})
        if method == "raven.api.raven_message.send_message":
            payload = json.loads(request.content)
            name, text = f"m{len(rows)}", payload["text"]
            log.append(f"send:{text}")
            if text.startswith("/"):
                reply, key = ("<p>1. " + _TITLE + "</p>" if text == "/مواد" else "<p>/درس ملف</p>"), "command"
            elif question_reply == "notice":
                reply, key = f"<p>{_NOTICE}</p>", f"notice-{name}-0"
            else:
                reply, key = "<p>answer</p><p>المصادر: x</p>", "job-reply"
            rows.append({"name": f"r{name}", "owner": "bot@x.invalid", "linked_message": name,
                         "channel_id": payload["channel_id"], "text": reply,
                         **({"json": json.dumps({"rag_reply_key": key})} if json_in_page else {}),
                         "_key": key})
            return httpx.Response(200, json={"message": {"name": name}})
        if method == "raven.api.chat_stream.get_messages":
            channel = request.url.params["channel_id"]
            page = [{k: v for k, v in row.items() if k != "_key"} for row in rows if row["channel_id"] == channel]
            return httpx.Response(200, json={"message": {"messages": page}})
        if method == "frappe.client.get_value":
            row = next(row for row in rows if row["name"] == request.url.params["filters"])
            log.append("get_value")
            return httpx.Response(200, json={"message": {"json": json.dumps({"rag_reply_key": row["_key"]})}})
        raise AssertionError(method)

    return httpx.Client(transport=httpx.MockTransport(handler))


def _run_raven(report: e2e.Report, session: httpx.Client, pacer) -> None:
    e2e.run_raven(report, session, "https://site.invalid", bot="bot@x.invalid", course_title=_TITLE,
                  question="What is the code?", pacer=pacer, notice=_NOTICE, window_seconds=300)


def test_one_pacer_paces_every_question_of_both_channels_and_no_command(monkeypatch) -> None:
    log: list[str] = []
    t = _FakeTime()
    pacer = _LoggedPacer(log, t)
    report = e2e.Report()
    e2e.run_mobile(report, _mobile_answers_429(log, monkeypatch), course=_COURSE, gpu=True, images=True,
                   question="What is the code?", pacer=pacer)
    _run_raven(report, _raven(log, question_reply="answer"), pacer)

    questions = [i for i, entry in enumerate(log) if entry == "ask:question"
                 or (entry.startswith("send:") and not entry.startswith("send:/"))]
    # mobile: whole course, one lesson, none, thanks, the unsent image, four image asks (the file is
    # never ready here); Raven: the question, the thread's root, the thread's question.
    assert len(questions) == 12
    assert all(log[i - 1].startswith("wait:") for i in questions), log
    assert sum(entry.startswith("wait:") for entry in log) == 12, "commands and refusal checks are not paced"
    # The 11th question (Raven's thread root) waited for the first ten to leave the window, plus the margin.
    assert t.slept == [302]
    assert log[questions[10] - 1] == "wait:302" and log[questions[10]] == "send:سؤال جديد في thread"


def test_a_mobile_429_is_rate_limited_with_its_retry_after_and_stops_its_dependent_checks(monkeypatch, capsys) -> None:
    report = e2e.Report()
    e2e.run_mobile(report, _mobile_answers_429([], monkeypatch), course=_COURSE, gpu=True, images=False,
                   question="q", pacer=_LoggedPacer([], _FakeTime()))
    limited = [row for row in report.rows if row[2].startswith(e2e.RATE_LIMITED)]
    # whole course (+3 that depend on it), one lesson, none, thanks (+ its list), the unsent image
    assert report.rate_limited_rows == len(limited) == 9
    assert all("Retry-After=42" in detail for _, ok, detail in limited) and not report.passed
    out = capsys.readouterr().out
    assert "RATE_LIMITED  ask the whole course" in out and "depends on" in out
    assert "FAIL  ask the whole course" not in out


def test_a_raven_limit_notice_is_rate_limited_not_a_fail(capsys) -> None:
    log: list[str] = []
    report = e2e.Report()
    _run_raven(report, _raven(log, question_reply="notice"), _LoggedPacer(log, _FakeTime()))
    names = {name for name, _, detail in report.rows if detail.startswith(e2e.RATE_LIMITED)}
    assert names == {"the placeholder becomes the final answer with sources",
                     "a question inside the thread is answered inside it"}
    assert "Retry-After=<=300s" in capsys.readouterr().out


def test_the_reply_key_is_read_from_the_message_when_the_page_lacks_it() -> None:
    log: list[str] = []
    report = e2e.Report()
    _run_raven(report, _raven(log, question_reply="notice", json_in_page=False), _LoggedPacer(log, _FakeTime()))
    assert "get_value" in log and report.rate_limited_rows == 2


def test_a_raven_answer_passes_and_is_never_taken_for_a_notice() -> None:
    report = e2e.Report()
    _run_raven(report, _raven([], question_reply="answer"), _LoggedPacer([], _FakeTime()))
    assert report.passed and report.rate_limited_rows == 0


def test_raven_refusal_is_told_by_the_reply_key_then_the_limits_own_text() -> None:
    notice_html = f"<p>{_NOTICE}</p>"
    assert e2e.raven_refusal('{"rag_reply_key": "notice-m1-0"}', notice_html, _NOTICE) == e2e.RATE_LIMITED
    assert e2e.raven_refusal({"rag_reply_key": "notice-m1-0"}, "<p>another refusal</p>", _NOTICE) == e2e.REFUSED
    # The same words under an answer's key are an answer, and no key is no refusal.
    assert e2e.raven_refusal({"rag_reply_key": "8c0f-reply"}, notice_html, _NOTICE) is None
    assert e2e.raven_refusal(None, notice_html, _NOTICE) is None
    assert e2e.raven_refusal("not json", notice_html, _NOTICE) is None
    # A limit the server cannot say (a window of 90.5 s) still marks the refusal, as REFUSED.
    assert e2e.limit_notice(10, 90.5) is None
    assert e2e.raven_refusal({"rag_reply_key": "notice-m1-0"}, notice_html, None) == e2e.REFUSED


def test_the_notice_key_prefix_is_the_inbox_s_own() -> None:
    import inspect

    from scr.integrations.frappe_rest.inbox import RavenInboxPoller

    assert f'reply_key=f"{e2e.NOTICE_REPLY_KEY_PREFIX}{{message_id}}-{{revision}}"' in inspect.getsource(
        RavenInboxPoller._skip_notice)


def test_main_refuses_a_nonsense_pace() -> None:
    with pytest.raises(SystemExit):
        e2e.main(["--site", "https://s.invalid", "--api", "https://a.invalid", "--credentials", "/nonexistent",
                  "--course", "c", "--rate-limit", "0"])
