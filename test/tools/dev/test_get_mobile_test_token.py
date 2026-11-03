"""The PKCE helper builds the app's own request and never trusts a wrong callback."""

from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest

from tools.dev.get_mobile_test_token import authorize_url, code_from_callback, pkce_pair


def test_pkce_pair_is_s256_of_the_verifier() -> None:
    verifier, challenge = pkce_pair()
    assert 43 <= len(verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expected


def test_authorize_url_names_the_mobile_client_and_pkce() -> None:
    url = authorize_url("https://staging.example", challenge="c" * 43, state="s1")
    query = parse_qs(urlsplit(url).query)
    assert url.startswith("https://staging.example/api/method/frappe.integrations.oauth2.authorize?")
    assert query["client_id"] == ["eye_college_mobile"]
    assert query["redirect_uri"] == ["eyecollege://callback"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["response_type"] == ["code"] and query["state"] == ["s1"]


def test_code_from_callback_checks_address_and_state() -> None:
    assert code_from_callback("eyecollege://callback?code=abc&state=s1", state="s1") == "abc"
    for bad in (
        "https://evil.example/callback?code=abc&state=s1",
        "eyecollege://callback?code=abc&state=other",
        "eyecollege://callback?state=s1",
        "eyecollege://callback?error=access_denied&state=s1",
    ):
        with pytest.raises(ValueError):
            code_from_callback(bad, state="s1")
