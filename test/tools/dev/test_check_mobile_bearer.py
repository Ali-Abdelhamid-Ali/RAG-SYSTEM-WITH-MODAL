"""The production bearer probe runs our verifier and never prints the token or e-mail."""

from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from tools.dev.check_mobile_bearer import main, site_origin

TOKEN = "student-token-abc123"
EMAIL = "student01@example.edu"


def _fake_frappe(*, bootstrap: dict | None = None) -> tuple[httpx.Client, list[str]]:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        if path.endswith("oauth2.introspect_token"):
            token = parse_qs(request.content.decode())["token"][0]
            if token != TOKEN:
                return httpx.Response(200, json={"active": False})
            return httpx.Response(200, json={
                "active": True, "client_id": "eye_college_mobile", "exp": int(time.time()) + 3600,
                "scope": "all openid", "email": EMAIL,
            })
        if path.endswith("frappe.auth.get_logged_user"):
            if request.headers.get("authorization") != f"Bearer {TOKEN}":
                return httpx.Response(401, json={"exc_type": "AuthenticationError"})
            return httpx.Response(200, json={"message": EMAIL})
        if path.endswith("get_bootstrap"):
            return httpx.Response(200, json=bootstrap or {"message": {"data": {
                "feature_flags": {"assistant_grounded": False}, "registration_state": "student"}}})
        return httpx.Response(404, json={})

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False), calls


def _token_file(tmp_path: Path) -> Path:
    path = tmp_path / "token.json"
    path.write_text(json.dumps({"access_token": TOKEN, "expires_in": 3600}), encoding="utf-8")
    return path


def test_probe_passes_and_prints_no_secret(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    client, calls = _fake_frappe()
    code = main(["--site", "https://site.example", "--token-file", str(_token_file(tmp_path))], http_client=client)
    out = capsys.readouterr().out
    assert code == 0 and "RESULT: PASS" in out
    assert "served from cache = True" in out
    assert "random token: REFUSED" in out
    assert "sub matches introspected email = True" in out
    assert "assistant_grounded = False" in out and "assistant_service_bot present = False" in out
    assert TOKEN not in out and EMAIL not in out
    # student token: introspect + logged_user once; cache hit adds none; random token: introspect only.
    assert sum(path.endswith("introspect_token") for path in calls) == 2
    assert sum(path.endswith("get_logged_user") for path in calls) == 1


def test_probe_fails_when_the_student_token_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    client, _ = _fake_frappe()
    path = tmp_path / "token.json"
    path.write_text(json.dumps({"access_token": "someone-elses"}), encoding="utf-8")
    assert main(["--site", "https://site.example", "--token-file", str(path)], http_client=client) == 1
    out = capsys.readouterr().out
    assert "student token: REFUSED (401)" in out and "RESULT: FAIL" in out


def test_bootstrap_reports_bot_presence_only(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    client, _ = _fake_frappe(bootstrap={"message": {"data": {"raven": {"assistant_service_bot": "bot-x"}}}})
    main(["--site", "https://site.example", "--token-file", str(_token_file(tmp_path))], http_client=client)
    assert "assistant_service_bot present = True" in capsys.readouterr().out


def test_site_must_be_an_https_origin() -> None:
    for bad in ("http://site.example", "https://site.example/path", "https://site.example?x=1"):
        with pytest.raises(SystemExit):
            site_origin(bad)
