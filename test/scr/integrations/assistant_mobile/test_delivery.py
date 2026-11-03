"""The mobile delivery stores nothing new and forgets the question's image once answered."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import anyio
import pytest

from scr.integrations.assistant_mobile.delivery import MobileStoredDelivery
from scr.integrations.raven_job_contract import RavenDeliveryTerminal

CHANNEL = "mobile:" + "c" * 64


def _payload(channel_id: str = CHANNEL):
    return SimpleNamespace(job_id=uuid4(), channel_id=channel_id, question_message_id="mobile:q1",
                           reply_message_id="mobile-reply-1")


def test_delivery_forgets_the_image_and_answers_the_receipt() -> None:
    forgotten = []
    delivery = MobileStoredDelivery(forget_image=lambda **arguments: forgotten.append(arguments))
    receipt = anyio.run(lambda: delivery.deliver(_payload()))
    assert receipt.raven_reply_message_id == "mobile-reply-1"
    assert forgotten == [{"channel_id": CHANNEL, "message_id": "mobile:q1"}]


def test_a_failing_forget_never_fails_the_delivery() -> None:
    def broken(**arguments):
        raise ConnectionError("redis down")

    receipt = anyio.run(lambda: MobileStoredDelivery(forget_image=broken).deliver(_payload()))
    assert receipt.requested_reply_message_id == "mobile-reply-1"


def test_a_raven_channel_is_refused() -> None:
    with pytest.raises(RavenDeliveryTerminal):
        anyio.run(lambda: MobileStoredDelivery().deliver(_payload("student _ bot")))
