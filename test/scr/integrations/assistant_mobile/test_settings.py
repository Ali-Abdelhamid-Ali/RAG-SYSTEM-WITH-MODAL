"""``AssistantMobileSettings``: strict, range-checked, read once (WS3)."""

from __future__ import annotations

from datetime import UTC

import pytest

from scr.integrations.assistant_mobile.settings import ASSISTANT_MOBILE_API_VARIABLE, AssistantMobileSettings


def test_the_defaults_are_the_contracts() -> None:
    settings = AssistantMobileSettings.from_environment({})
    assert settings == AssistantMobileSettings(
        enabled=False, sync_wait_seconds=20.0, poll_interval_seconds=0.5, rate_limit_per_window=10,
        rate_window_seconds=600, token_cache_seconds=60, time_zone="UTC",
    )
    assert settings.zone is UTC
    assert ASSISTANT_MOBILE_API_VARIABLE == "ASSISTANT_MOBILE_API_ENABLED"


def test_every_variable_is_read() -> None:
    settings = AssistantMobileSettings.from_environment({
        "ASSISTANT_MOBILE_API_ENABLED": "true", "ASSISTANT_SYNC_WAIT_SECONDS": "0",
        "ASSISTANT_SYNC_POLL_SECONDS": "0.1", "ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW": "3",
        "ASSISTANT_MOBILE_RATE_WINDOW_SECONDS": "60", "ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS": "0",
        "ASSISTANT_MOBILE_TIME_ZONE": "Asia/Riyadh",
    })
    assert (settings.enabled, settings.sync_wait_seconds, settings.poll_interval_seconds) == (True, 0.0, 0.1)
    assert (settings.rate_limit_per_window, settings.rate_window_seconds, settings.token_cache_seconds) == (3, 60, 0)
    assert str(settings.zone) == "Asia/Riyadh"


@pytest.mark.parametrize(("name", "value"), [
    ("ASSISTANT_MOBILE_API_ENABLED", "yes please"),
    ("ASSISTANT_SYNC_WAIT_SECONDS", "61"),
    ("ASSISTANT_SYNC_WAIT_SECONDS", "soon"),
    ("ASSISTANT_SYNC_POLL_SECONDS", "0"),
    ("ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW", "0"),
    ("ASSISTANT_MOBILE_RATE_LIMIT_PER_WINDOW", "2.5"),
    ("ASSISTANT_MOBILE_RATE_WINDOW_SECONDS", "0"),
    ("ASSISTANT_MOBILE_TOKEN_CACHE_SECONDS", "-1"),
    ("ASSISTANT_MOBILE_TIME_ZONE", "Mars/Olympus"),
])
def test_a_bad_value_refuses_startup(name, value) -> None:
    with pytest.raises(RuntimeError, match=name):
        AssistantMobileSettings.from_environment({name: value})
