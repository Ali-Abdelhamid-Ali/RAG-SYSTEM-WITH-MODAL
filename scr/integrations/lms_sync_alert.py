"""The Raven DM adapter of the LMS-sync alert port (release 2026-11-08, C2).

``RavenDmAlert`` posts the fixed alert text, as the assistant account, into the
DM channel the operator names in ``RAG_LMS_SYNC_ALERT_RAVEN_CHANNEL`` (an
existing channel between the admin and the bot; nothing is created).  Locked
by default: an empty channel builds no sink.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from scr.stores.library.lms_alert import (
    LMS_SYNC_ALERT_TEXT,
    LmsSyncAlertSettings,
    LmsSyncAlertSink,
    ThrottledLmsSyncAlert,
)

__all__ = ["RavenDmAlert", "build_lms_sync_alert"]


class RavenDmAlert:
    def __init__(self, client: Any, *, channel_id: str) -> None:
        self._client = client
        self._channel_id = channel_id

    def __call__(self, failure_code: str) -> None:
        self._client.send_message(self._channel_id, LMS_SYNC_ALERT_TEXT.format(code=failure_code))


def build_lms_sync_alert(integration: Any, *, environ: Mapping[str, str] | None = None) -> LmsSyncAlertSink | None:
    """The throttled DM alert, or ``None`` (channel empty, or not ``rest`` mode)."""

    settings = LmsSyncAlertSettings.from_environment(environ)
    if not settings.enabled or getattr(integration, "mode", None) != "rest":
        return None
    return ThrottledLmsSyncAlert(
        RavenDmAlert(integration.rest_client(), channel_id=settings.channel),
        min_interval_seconds=settings.min_interval_seconds,
    )
