"""``FrappeRestSettings`` and ``RavenIntegrationSettings``: defaults and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from scr.integrations.frappe_rest.settings import (
    DEFAULT_PLACEHOLDER_TEXT,
    RAVEN_INTEGRATION_MODES,
    FrappeRestSettings,
    FrappeRestSettingsError,
    RavenIntegrationSettings,
)

_REQUIRED = {
    "FRAPPE_REST_BASE_URL": "https://motc.example.invalid/",
    "FRAPPE_REST_ASSISTANT_KEY_FILE": "/run/frappe-rest/assistant.key",
    "FRAPPE_REST_SERVICE_KEY_FILE": "/run/frappe-rest/service.key",
    "FRAPPE_REST_ASSISTANT_USER": "assistant@example.invalid",
}


def test_the_default_mode_is_rest_and_the_bridge_is_an_explicit_choice() -> None:
    # WS4 (2026-10-29): the default flipped from ``legacy_bridge`` to ``rest``.
    assert RavenIntegrationSettings.from_environment({}).mode == "rest"
    assert RavenIntegrationSettings.from_environment({"RAVEN_INTEGRATION_MODE": "  "}).mode == "rest"
    assert RavenIntegrationSettings.from_environment({"RAVEN_INTEGRATION_MODE": "legacy_bridge"}).mode == "legacy_bridge"
    assert RAVEN_INTEGRATION_MODES == ("legacy_bridge", "rest")


def test_the_rest_mode_is_accepted_and_a_typo_refuses() -> None:
    assert RavenIntegrationSettings.from_environment({"RAVEN_INTEGRATION_MODE": "rest"}).mode == "rest"
    for bad in ("REST", "bridge", "true"):
        with pytest.raises(FrappeRestSettingsError, match="RAVEN_INTEGRATION_MODE"):
            RavenIntegrationSettings.from_environment({"RAVEN_INTEGRATION_MODE": bad})


def test_every_default_is_applied_and_the_base_url_loses_its_slash() -> None:
    settings = FrappeRestSettings.from_environment(_REQUIRED)
    assert settings.base_url == "https://motc.example.invalid"
    assert settings.assistant_key_file == Path("/run/frappe-rest/assistant.key")
    assert (settings.connect_timeout_seconds, settings.request_timeout_seconds) == (5.0, 15.0)
    assert (settings.pool_size, settings.max_retries) == (10, 2)
    assert (settings.backoff_seconds, settings.backoff_max_seconds) == (0.5, 5.0)
    assert (settings.circuit_failure_threshold, settings.circuit_reset_seconds) == (5, 30.0)
    assert (settings.identity_cache_seconds, settings.identity_cache_entries) == (60.0, 512)
    assert settings.max_file_bytes == 25 * 1024 * 1024
    assert settings.site_timezone == "UTC"
    assert settings.placeholder_text == DEFAULT_PLACEHOLDER_TEXT


def test_numbers_are_read_from_their_own_variables() -> None:
    settings = FrappeRestSettings.from_environment(
        {**_REQUIRED, "FRAPPE_REST_MAX_RETRIES": "0", "FRAPPE_REST_POOL_SIZE": "3", "FRAPPE_REST_SITE_TIMEZONE": "Africa/Cairo"}
    )
    assert (settings.max_retries, settings.pool_size, settings.zone.key) == (0, 3, "Africa/Cairo")


@pytest.mark.parametrize("missing", sorted(_REQUIRED))
def test_each_required_variable_is_required(missing: str) -> None:
    env = {key: value for key, value in _REQUIRED.items() if key != missing}
    with pytest.raises(FrappeRestSettingsError, match=missing):
        FrappeRestSettings.from_environment(env)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://motc.example.invalid",
        "https://user:pass@motc.example.invalid",
        "https://motc.example.invalid/?x=1",
        "https://motc.example.invalid/#f",
        "motc.example.invalid",
        "https://motc.example.invalid:99999",
    ],
)
def test_a_base_url_with_credentials_query_or_odd_scheme_refuses(url: str) -> None:
    with pytest.raises(FrappeRestSettingsError, match="FRAPPE_REST_BASE_URL"):
        FrappeRestSettings.from_environment({**_REQUIRED, "FRAPPE_REST_BASE_URL": url})


def test_a_relative_key_file_refuses() -> None:
    with pytest.raises(FrappeRestSettingsError, match="FRAPPE_REST_SERVICE_KEY_FILE"):
        FrappeRestSettings.from_environment({**_REQUIRED, "FRAPPE_REST_SERVICE_KEY_FILE": "service.key"})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FRAPPE_REST_MAX_RETRIES", "6"),
        ("FRAPPE_REST_MAX_RETRIES", "1.5"),
        ("FRAPPE_REST_POOL_SIZE", "0"),
        ("FRAPPE_REST_CONNECT_TIMEOUT_SECONDS", "0"),
        ("FRAPPE_REST_REQUEST_TIMEOUT_SECONDS", "nan"),
        ("FRAPPE_REST_CIRCUIT_FAILURE_THRESHOLD", "0"),
        ("FRAPPE_REST_IDENTITY_CACHE_SECONDS", "-1"),
        ("FRAPPE_REST_MAX_FILE_BYTES", "999999999"),
        ("FRAPPE_REST_BACKOFF_SECONDS", "abc"),
    ],
)
def test_a_number_out_of_range_names_its_variable(name: str, value: str) -> None:
    with pytest.raises(FrappeRestSettingsError, match=name):
        FrappeRestSettings.from_environment({**_REQUIRED, name: value})


def test_backoff_max_below_backoff_refuses_and_a_bad_zone_refuses() -> None:
    with pytest.raises(FrappeRestSettingsError, match="BACKOFF_MAX"):
        FrappeRestSettings.from_environment(
            {**_REQUIRED, "FRAPPE_REST_BACKOFF_SECONDS": "2", "FRAPPE_REST_BACKOFF_MAX_SECONDS": "1"}
        )
    with pytest.raises(FrappeRestSettingsError, match="FRAPPE_REST_SITE_TIMEZONE"):
        FrappeRestSettings.from_environment({**_REQUIRED, "FRAPPE_REST_SITE_TIMEZONE": "Mars/Base"})


def test_an_assistant_user_with_whitespace_refuses() -> None:
    with pytest.raises(FrappeRestSettingsError, match="FRAPPE_REST_ASSISTANT_USER"):
        FrappeRestSettings.from_environment({**_REQUIRED, "FRAPPE_REST_ASSISTANT_USER": "a b@example.invalid"})


def test_a_thread_per_question_is_off_unless_named_true() -> None:
    """2026-11-09: ``RAVEN_INBOX_REPLY_IN_NEW_THREAD`` (default false)."""
    from scr.integrations.frappe_rest.settings import RavenInboxSettings

    assert RavenInboxSettings.from_environment({}).reply_in_new_thread is False
    assert RavenInboxSettings.from_environment({"RAVEN_INBOX_REPLY_IN_NEW_THREAD": " TRUE "}).reply_in_new_thread
    with pytest.raises(FrappeRestSettingsError, match="RAVEN_INBOX_REPLY_IN_NEW_THREAD"):
        RavenInboxSettings.from_environment({"RAVEN_INBOX_REPLY_IN_NEW_THREAD": "yes"})
    with pytest.raises(FrappeRestSettingsError, match="RAVEN_INBOX_REPLY_IN_NEW_THREAD"):
        RavenInboxSettings(reply_in_new_thread="true")  # type: ignore[arg-type]
