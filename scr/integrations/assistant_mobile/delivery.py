"""The mobile implementation of the dispatcher's ``DeliveryPort`` (review-fix-a).

A mobile question is an ordinary answer job in a ``mobile:`` channel
(``scr/shared/mobile_channel.py``).  When the dispatcher delivers it, the
answer (or the failure notice) is already stored on the job, and the app
reads it with ``GET /v1/assistant/turns/{request_id}``; so ``deliver`` makes
no network call and answers a receipt that names the requested reply id,
which satisfies both of the dispatcher's receipt rules
(``_receipt_confirms_reply``).  When the question carried an image, it is
forgotten here (``forget_image``), once its answer or failure notice is
stored (2026-11-03: a mobile image is kept only until then).  ``MobileChannelDeliveryRouter``
(``channel.py``) sends mobile channels here and every other one to Raven.

``answering``: it imports only the delivery contract and the platform's
``mobile:`` id family.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import anyio

from scr.integrations.raven_job_contract import (
    RavenDeliveryCallback,
    RavenDeliveryReceipt,
    RavenDeliveryTerminal,
)
from scr.shared.mobile_channel import is_mobile_channel

__all__ = ["MobileStoredDelivery"]

LOGGER = logging.getLogger("rag.assistant.mobile")


class MobileStoredDelivery:
    """``DeliveryPort`` for mobile channels: the stored answer is the delivery."""

    #: The receipt names the requested reply id itself (name equality holds).
    assigns_reply_names = False

    def __init__(self, *, forget_image: Callable[..., None] | None = None) -> None:
        self._forget_image = forget_image

    async def deliver(self, payload: RavenDeliveryCallback) -> RavenDeliveryReceipt:
        if not is_mobile_channel(payload.channel_id):
            # Never a silent receipt for a Raven question: the router is wrong.
            raise RavenDeliveryTerminal("not a mobile channel")
        reply = str(payload.reply_message_id)
        if self._forget_image is not None:
            forget = self._forget_image
            try:
                await anyio.to_thread.run_sync(
                    lambda: forget(channel_id=payload.channel_id, message_id=payload.question_message_id)
                )
            except Exception as error:  # noqa: BLE001 - the image TTL removes it anyway
                LOGGER.warning("mobile_image_forget_failed error_class=%s", type(error).__name__)
        return RavenDeliveryReceipt(job_id=payload.job_id, raven_reply_message_id=reply, requested_reply_message_id=reply)

    async def close(self) -> None:
        return None
