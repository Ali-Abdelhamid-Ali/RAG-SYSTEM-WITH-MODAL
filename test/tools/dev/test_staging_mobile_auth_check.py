"""``staging_mobile_auth_check``: prints shapes and the three values, never the token or the e-mail."""

from __future__ import annotations

import json
import time

import httpx

from tools.dev import staging_mobile_auth_check as check

TOKEN = "staging_token_value_SECRET_123"
EMAIL = "real.student@example.invalid"


def _client(seen: list[httpx.Request]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == check.INTROSPECT_PATH:
            return httpx.Response(200, json={
                "active": True, "client_id": "eye_college_mobile", "exp": int(time.time()) + 1800,
                "scope": "all openid", "email": EMAIL, "trusted_client": 0,
            })
        if request.url.path == check.LOGGED_USER_PATH:
            return httpx.Response(200, json={"message": EMAIL})
        return httpx.Response(200, json={"message": {"data": {"status": "answered"}, "meta": {}}})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_nothing_secret_is_printed(capsys) -> None:
    seen: list[httpx.Request] = []
    with _client(seen) as client:
        check.introspect(client, "https://staging.test", TOKEN)
        check.logged_user(client, "https://staging.test", TOKEN)
        check.ask(client, "http://127.0.0.1:18080", TOKEN, course="ANATOMY", question="q")
    out = capsys.readouterr()
    printed = out.out + out.err
    assert TOKEN not in printed and EMAIL not in printed
    assert "active = True" in printed and "client_id = 'eye_college_mobile'" in printed
    assert "exp in minutes = " in printed and "email:str" in printed and "status = 'answered'" in printed
    assert [request.url.path for request in seen] == [check.INTROSPECT_PATH, check.LOGGED_USER_PATH, check.ASK_PATH]
    assert "authorization" not in seen[0].headers
    assert seen[1].headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(seen[2].content)["course"] == "ANATOMY"


def test_the_token_comes_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv(check.TOKEN_VARIABLE, f"  {TOKEN} ")
    assert check._token() == TOKEN


def test_ask_polls_the_same_request_id_until_a_final_status(monkeypatch, capsys) -> None:
    monkeypatch.setattr(check, "POLL_SECONDS", 0.0)
    polls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            request_id = json.loads(request.content)["request_id"]
            polls.append(request_id)
            return httpx.Response(200, json={"message": {"data": {"status": "request_in_progress"}, "meta": {}}})
        polls.append(request.url.path.rsplit("/", 1)[-1])
        status = "answered" if len(polls) >= 3 else "request_in_progress"
        return httpx.Response(200, json={"message": {"data": {
            "status": status, "answer": "The cornea {{1}}.", "citations": [{"title": "Book"}]}, "meta": {}}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        check.ask(client, "http://api.test", TOKEN, course="C1", question="q", wait_seconds=30)
    out = capsys.readouterr().out
    assert len(set(polls)) == 1 and len(polls) == 3, "every poll reads the request_id the ask sent"
    assert "final status = 'answered'" in out and "source: 'Book'" in out
    assert TOKEN not in out


def test_read_checks_pass_on_a_course_filtered_history_and_status(capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == check.STATUS_PATH:
            if "authorization" not in request.headers:
                return httpx.Response(401, json={"exc_type": "AuthenticationError"})
            return httpx.Response(200, json={"message": {"data": {"assistant_grounded": True}, "meta": {}}})
        course = request.url.params.get("course")
        turns = [{"course": "C1"}, {"course": "C2"}]
        kept = [turn for turn in turns if course in (None, turn["course"])]
        return httpx.Response(200, json={"message": {"data": {"turns": kept}, "meta": {}}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert check.read_checks(client, "http://api.test", TOKEN, course="C1") is True
    out = capsys.readouterr().out
    assert "FAIL" not in out and TOKEN not in out


def test_upload_waits_until_every_file_is_ready(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(check, "POLL_SECONDS", 0.0)
    note = tmp_path / "notes.txt"
    note.write_text("cornea notes")
    lists = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert b'filename="notes.txt"' in request.content and TOKEN in request.headers["authorization"]
            return httpx.Response(202, json={"message": {"data": {"files": [{"file_id": "f1", "filename": "notes.txt"}]}}})
        lists.append(request.url.params["course"])
        status = "ready" if len(lists) >= 2 else "processing"
        return httpx.Response(200, json={"message": {"data": {"files": [{"file_id": "f1", "status": status}]}}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert check.upload(client, "http://api.test", TOKEN, course="C1", paths=[note], wait_seconds=30) is True
    out = capsys.readouterr().out
    assert "notes.txt: ready" in out and lists == ["C1", "C1"] and TOKEN not in out
