"""``tools/dev/assistant_e2e.py``: the end-to-end check signs in like the app and reports PASS/FAIL rows."""

from __future__ import annotations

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
