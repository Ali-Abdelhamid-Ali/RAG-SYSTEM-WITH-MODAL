"""Key files: owner-only, one ``key:secret`` line, and never rendered."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scr.integrations.frappe_rest.credentials import FrappeApiCredential, FrappeCredentialError, load_api_credential

_LABEL = "FRAPPE_REST_ASSISTANT_KEY_FILE"


def _key_file(tmp_path: Path, text: str, mode: int = 0o600) -> Path:
    path = tmp_path / "assistant.key"
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_a_key_file_loads_and_builds_the_token_header(tmp_path: Path) -> None:
    credential = load_api_credential(_key_file(tmp_path, "abc123:s3cr3t-value\n"), label=_LABEL)
    assert credential.authorization() == "token abc123:s3cr3t-value"


def test_neither_half_reaches_repr_or_str(tmp_path: Path) -> None:
    credential = load_api_credential(_key_file(tmp_path, "abc123:s3cr3t-value"), label=_LABEL)
    for rendered in (repr(credential), str(credential)):
        assert "abc123" not in rendered and "s3cr3t-value" not in rendered


@pytest.mark.parametrize("text", ["", "no-colon", "a:b:c", "a:", ":b", "a b:c", "a:b\nc:d"])
def test_a_malformed_file_refuses_without_quoting_it(tmp_path: Path, text: str) -> None:
    with pytest.raises(FrappeCredentialError) as caught:
        load_api_credential(_key_file(tmp_path, text), label=_LABEL)
    assert _LABEL in str(caught.value)
    if text:
        assert text not in str(caught.value)


def test_a_group_readable_file_refuses(tmp_path: Path) -> None:
    with pytest.raises(FrappeCredentialError, match="0600"):
        load_api_credential(_key_file(tmp_path, "a:b", mode=0o640), label=_LABEL)


def test_a_symlink_or_missing_file_refuses(tmp_path: Path) -> None:
    target = _key_file(tmp_path, "a:b")
    link = tmp_path / "link.key"
    link.symlink_to(target)
    with pytest.raises(FrappeCredentialError, match="regular file"):
        load_api_credential(link, label=_LABEL)
    with pytest.raises(FrappeCredentialError, match="not readable"):
        load_api_credential(tmp_path / "absent.key", label=_LABEL)


def test_a_credential_refuses_control_characters() -> None:
    with pytest.raises(FrappeCredentialError):
        FrappeApiCredential(api_key="a\tb", api_secret="c")
