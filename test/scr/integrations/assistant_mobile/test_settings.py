"""``AssistantMobileSettings``: strict, range-checked, read once (WS3)."""

from __future__ import annotations

from datetime import UTC

import pytest

from scr.integrations.assistant_mobile.settings import ASSISTANT_MOBILE_API_VARIABLE, AssistantMobileSettings


def test_the_defaults_are_the_contracts() -> None:
    settings = AssistantMobileSettings.from_environment({})
    assert settings == AssistantMobileSettings(
        enabled=False, sync_wait_seconds=20.0, poll_interval_seconds=0.5, rate_limit_per_window=10,
        rate_window_seconds=300, token_cache_seconds=300, token_negative_cache_seconds=30,
        allowed_client_ids=("eye_college_mobile",), failed_auth_per_minute=20, client_ip_header="", time_zone="UTC",
    )
    assert settings.zone is UTC
    assert ASSISTANT_MOBILE_API_VARIABLE == "ASSISTANT_MOBILE_API_ENABLED"


def test_every_variable_is_read() -> None:
    settings = AssistantMobileSettings.from_environment({
        "ASSISTANT_MOBILE_API_ENABLED": "true", "ASSISTANT_SYNC_WAIT_SECONDS": "0",
        "ASSISTANT_SYNC_POLL_SECONDS": "0.1", "ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW": "3",
        "ASSISTANT_MOBILE_RATE_WINDOW_SECONDS": "60", "ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS": "0",
        "ASSISTANT_MOBILE_TIME_ZONE": "Asia/Riyadh", "ASSISTANT_MOBILE_TOKEN_NEGATIVE_CACHE_SECONDS": "0",
        "ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS": " eye_college_mobile , other_app,eye_college_mobile",
        "ASSISTANT_MOBILE_FAILED_AUTH_PER_MINUTE": "5", "ASSISTANT_MOBILE_CLIENT_IP_HEADER": " X-Real-IP ",
        "ASSISTANT_MOBILE_DEV_TOKEN_SITE": " https://site.example/ ",
    })
    assert (settings.enabled, settings.sync_wait_seconds, settings.poll_interval_seconds) == (True, 0.0, 0.1)
    assert (settings.rate_limit_per_window, settings.rate_window_seconds, settings.token_cache_seconds) == (3, 60, 0)
    assert str(settings.zone) == "Asia/Riyadh"
    assert settings.token_negative_cache_seconds == 0
    assert settings.allowed_client_ids == ("eye_college_mobile", "other_app")
    assert (settings.failed_auth_per_minute, settings.client_ip_header) == (5, "x-real-ip")
    assert settings.dev_token_site == "https://site.example"


@pytest.mark.parametrize(("name", "value"), [
    ("ASSISTANT_MOBILE_API_ENABLED", "yes please"),
    ("ASSISTANT_SYNC_WAIT_SECONDS", "61"),
    ("ASSISTANT_SYNC_WAIT_SECONDS", "soon"),
    ("ASSISTANT_SYNC_POLL_SECONDS", "0"),
    ("ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW", "0"),
    ("ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW", "2.5"),
    ("ASSISTANT_MOBILE_RATE_WINDOW_SECONDS", "0"),
    ("ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS", "-1"),
    ("ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS", "3601"),
    ("ASSISTANT_MOBILE_TOKEN_NEGATIVE_CACHE_SECONDS", "3601"),
    ("ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS", " , ,"),
    ("ASSISTANT_MOBILE_ALLOWED_CLIENT_IDS", "eye college"),
    ("ASSISTANT_MOBILE_FAILED_AUTH_PER_MINUTE", "0"),
    ("ASSISTANT_MOBILE_CLIENT_IP_HEADER", "X Real IP"),
    ("ASSISTANT_MOBILE_TIME_ZONE", "Mars/Olympus"),
    ("ASSISTANT_MOBILE_DEV_TOKEN_SITE", "http://site.example"),
    ("ASSISTANT_MOBILE_DEV_TOKEN_SITE", "https://site.example/api"),
])
def test_a_bad_value_refuses_startup(name, value) -> None:
    with pytest.raises(RuntimeError, match=name):
        AssistantMobileSettings.from_environment({name: value})
