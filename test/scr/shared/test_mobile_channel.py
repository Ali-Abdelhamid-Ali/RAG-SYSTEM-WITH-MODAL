"""``scr/shared/mobile_channel.py``: the mobile id family and its one predicate (WS3)."""

from __future__ import annotations

from uuid import UUID

import pytest

from scr.shared.mobile_channel import (
    MOBILE_CHANNEL_PREFIX,
    is_mobile_channel,
    mobile_channel_id,
    mobile_message_id,
)

REQUEST_ID = UUID("6f1c2b0a-3d4e-4f5a-8b6c-7d8e9f0a1b2c")


def test_a_channel_is_deterministic_per_site_student_and_course() -> None:
    channel = mobile_channel_id("site", "student@example.invalid", "eye-anatomy")
    assert channel == mobile_channel_id("site", "student@example.invalid", "eye-anatomy")
    assert channel.startswith(MOBILE_CHANNEL_PREFIX) and len(channel) == len(MOBILE_CHANNEL_PREFIX) + 64
    others = {
        mobile_channel_id("other", "student@example.invalid", "eye-anatomy"),
        mobile_channel_id("site", "other@example.invalid", "eye-anatomy"),
        mobile_channel_id("site", "student@example.invalid", "eye-physiology"),
    }
    assert channel not in others and len(others) == 3


def test_the_message_is_the_request_id() -> None:
    assert mobile_message_id(REQUEST_ID) == "mobile:6f1c2b0a-3d4e-4f5a-8b6c-7d8e9f0a1b2c"
    with pytest.raises(ValueError):
        mobile_message_id(str(REQUEST_ID))  # type: ignore[arg-type]


@pytest.mark.parametrize(("value", "expected"), [
    (mobile_channel_id("s", "u", "c"), True), ("mobile:anything", True),
    ("student@example.invalid _ assistant@example.invalid", False), ("dm-api-flow-a", False), (None, False), (7, False),
])
def test_only_the_mobile_prefix_is_a_mobile_channel(value, expected) -> None:
    assert is_mobile_channel(value) is expected


@pytest.mark.parametrize("bad", [("", "u", "c"), ("s", "", "c"), ("s", "u", ""), ("s", None, "c")])
def test_an_empty_component_is_refused(bad) -> None:
    with pytest.raises(ValueError):
        mobile_channel_id(*bad)
