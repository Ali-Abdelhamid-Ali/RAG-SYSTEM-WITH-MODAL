from __future__ import annotations

from scr.integrations.local_dev_chat import local_anonymous_enabled


def test_local_anonymous_boolean_spellings_are_consistent(monkeypatch) -> None:
    for configured in ("1", "true", "TRUE"):
        monkeypatch.setenv("RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS", configured)
        assert local_anonymous_enabled() is True

    for configured in ("", "0", "false", "yes"):
        monkeypatch.setenv("RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS", configured)
        assert local_anonymous_enabled() is False
