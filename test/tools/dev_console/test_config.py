"""Where the console may listen, which site it signs for, and who it may sign as."""
from __future__ import annotations

from pathlib import Path

import pytest

from tools.dev_console.config import (
    IDENTITIES,
    SITE,
    ConsoleConfigurationError,
    ConsoleSettings,
    Identity,
    identity_by_key,
    require_local_site,
    require_loopback_bind,
    validate_channel,
    validate_synthetic_user,
)


def test_only_exactly_loopback_18090_is_accepted() -> None:
    require_loopback_bind("127.0.0.1", 18090)


@pytest.mark.parametrize(
    ("host", "port"),
    [
        ("0.0.0.0", 18090),
        ("::", 18090),
        ("::1", 18090),
        ("localhost", 18090),
        ("192.168.1.10", 18090),
        ("127.0.0.2", 18090),
        ("127.0.0.1", 18091),
        ("127.0.0.1", 80),
        ("", 18090),
    ],
)
def test_every_other_bind_is_refused(host, port) -> None:
    with pytest.raises(ConsoleConfigurationError, match="only on 127.0.0.1:18090"):
        require_loopback_bind(host, port)


@pytest.mark.parametrize("site", ["erp.university.edu", "raven.localhost.", "RAVEN.LOCALHOST", ""])
def test_a_site_other_than_the_local_one_is_refused(site) -> None:
    with pytest.raises(ConsoleConfigurationError, match="local site raven.localhost"):
        require_local_site(site)
    with pytest.raises(ConsoleConfigurationError):
        ConsoleSettings.from_environment({"RAVEN_DEV_CONSOLE_SITE": site or "other.site"})


def test_defaults_target_the_isolated_api_by_its_bridge_name() -> None:
    settings = ConsoleSettings.from_environment({})
    assert (settings.api_url, settings.api_authority, settings.site) == ("http://rag-chat-api:8080", "rag-chat-api:8080", SITE)
    assert settings.keyring_dir == Path("/run/dev-console/service-auth")
    assert settings.qdrant_url is None and settings.database_url is None


def test_host_mode_settings_are_accepted() -> None:
    settings = ConsoleSettings.from_environment({
        "RAVEN_DEV_CONSOLE_API_URL": "http://127.0.0.1:18081",
        "RAVEN_DEV_CONSOLE_KEYRING_DIR": "infrastructure/raven_isolated/.service-auth",
        "RAVEN_DEV_CONSOLE_QDRANT_URL": "http://127.0.0.1:6333",
        "RAVEN_DEV_CONSOLE_DATABASE_URL": "mysql+pymysql://synthetic:pw@raven-mariadb:3306/site",
    })
    assert settings.api_url == "http://127.0.0.1:18081"
    assert settings.api_authority == "rag-chat-api:8080"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("RAVEN_DEV_CONSOLE_API_URL", "https://erp.university.edu"),
        ("RAVEN_DEV_CONSOLE_API_URL", "http://user:pw@rag-chat-api:8080"),
        ("RAVEN_DEV_CONSOLE_API_URL", "http://rag-chat-api:8080/v1"),
        ("RAVEN_DEV_CONSOLE_API_AUTHORITY", "erp.university.edu"),
        ("RAVEN_DEV_CONSOLE_QDRANT_URL", "http://qdrant.university.edu:6333"),
        ("RAVEN_DEV_CONSOLE_QDRANT_URL", "http://10.0.0.5:6333"),
        ("RAVEN_DEV_CONSOLE_DATABASE_URL", "mysql+pymysql://root:hunter2-secret@db.university.edu/erp"),
        ("RAVEN_DEV_CONSOLE_DATABASE_URL", "mysql+pymysql://root:hunter2-secret@10.1.2.3/erp"),
        ("RAVEN_DEV_CONSOLE_DATABASE_URL", "not a url hunter2-secret"),
    ],
)
def test_a_non_local_target_is_refused_without_echoing_the_value(name, value) -> None:
    field = {
        "RAVEN_DEV_CONSOLE_API_URL": "api_url",
        "RAVEN_DEV_CONSOLE_API_AUTHORITY": "api_authority",
        "RAVEN_DEV_CONSOLE_QDRANT_URL": "qdrant_url",
        "RAVEN_DEV_CONSOLE_DATABASE_URL": "database_url",
    }[name]
    with pytest.raises(ConsoleConfigurationError) as refused:
        ConsoleSettings(**{field: value})
    assert value not in str(refused.value)
    assert "hunter2" not in str(refused.value)
    assert "university" not in str(refused.value)
    if field in {"api_url", "api_authority"}:
        # The relay's own target is a hard requirement: the console does not start.
        with pytest.raises(ConsoleConfigurationError):
            ConsoleSettings.from_environment({name: value})
    else:
        # A chunk source that is not local is dropped (never contacted); signing still starts.
        settings = ConsoleSettings.from_environment({name: value})
        assert getattr(settings, field) is None
        assert settings.refused_sources == (("qdrant",) if field == "qdrant_url" else ("database",))


def test_settings_never_render_the_database_url() -> None:
    settings = ConsoleSettings(database_url="mysql+pymysql://u:hunter2-secret@raven-mariadb/site")
    assert "hunter2" not in repr(settings)


def test_every_offered_identity_is_synthetic_with_unique_keys() -> None:
    assert len({identity.key for identity in IDENTITIES}) == len(IDENTITIES)
    assert {identity.role for identity in IDENTITIES} == {"student", "library-admin"}
    for identity in IDENTITIES:
        assert identity.user_id.endswith("@example.invalid")
        assert identity_by_key(identity.key) is identity
    with pytest.raises(KeyError):
        identity_by_key("root")


@pytest.mark.parametrize("value", ["student@university.edu", "@example.invalid", "Student@example.invalid", "a b@example.invalid"])
def test_a_non_synthetic_user_is_refused(value) -> None:
    with pytest.raises(ValueError):
        validate_synthetic_user(value)
    with pytest.raises(ValueError):
        Identity("x", value, "student", "x")


@pytest.mark.parametrize("value", ["", "ABC", "a-b", "a" * 141, "abc def"])
def test_a_malformed_channel_is_refused(value) -> None:
    with pytest.raises(ValueError):
        validate_channel(value)
