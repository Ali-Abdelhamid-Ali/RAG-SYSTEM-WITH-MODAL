"""The mobile implementation of the dispatcher's ``DeliveryPort`` (review-fix-a).

A mobile question is an ordinary answer job in a ``mobile:`` channel
(``scr/shared/mobile_channel.py``).  When the dispatcher delivers it, the
answer (or the failure notice) is already stored on the job, and the app
reads it with ``GET /v1/assistant/turns/{request_id}``; so ``deliver`` makes
no network call and answers a receipt that names the requested reply id,
which satisfies both of the dispatcher's receipt rules
(``_receipt_confirms_reply``).  ``MobileChannelDeliveryRouter``
(``channel.py``) sends mobile channels here and every other one to Raven.

``answering``: it imports only the delivery contract and the platform's
``mobile:`` id family.
"""

from __future__ import annotations

from scr.integrations.raven_job_contract import (
    RavenDeliveryCallback,
    RavenDeliveryReceipt,
    RavenDeliveryTerminal,
)
from scr.shared.mobile_channel import is_mobile_channel

__all__ = ["MobileStoredDelivery"]


class MobileStoredDelivery:
    """``DeliveryPort`` for mobile channels: the stored answer is the delivery."""

    #: The receipt names the requested reply id itself (name equality holds).
    assigns_reply_names = False

    async def deliver(self, payload: RavenDeliveryCallback) -> RavenDeliveryReceipt:
        if not is_mobile_channel(payload.channel_id):
            # Never a silent receipt for a Raven question: the router is wrong.
            raise RavenDeliveryTerminal("not a mobile channel")
        reply = str(payload.reply_message_id)
        return RavenDeliveryReceipt(job_id=payload.job_id, raven_reply_message_id=reply, requested_reply_message_id=reply)

    async def close(self) -> None:
        return None
