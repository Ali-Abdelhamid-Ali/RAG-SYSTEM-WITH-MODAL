"""Raven override limited to verified student-owned per-bot conversations."""

from __future__ import annotations

import frappe

from .events import (
    _authorized_thread_bot,
    _feature_enabled,
    _managed_bot_for_channel,
    _text,
    capture_library_selection_for_source,
    enqueue_verified_handoff,
    initial_dm_bot,
)


class BridgeRavenMessage:
    def handle_ai_message(self):
        user = getattr(self, "owner", None)
        channel_id = getattr(self, "channel_id", None)
        managed_bot = _managed_bot_for_channel(channel_id) if isinstance(channel_id, str) else None
        if managed_bot is not None and _feature_enabled() and isinstance(user, str) and _authorized_thread_bot(user, channel_id) is not None:
            # Suppress only the target bridge thread; all other Raven AI bots
            # retain Raven's native providers and dispatch behaviour.
            return None

        bot = initial_dm_bot(self) if managed_bot is not None and _feature_enabled() else None
        if bot is None and managed_bot is None:
            return super().handle_ai_message()
        if bot is None:
            # A managed student bot never falls through to Raven's native
            # providers, even if its sender, thread, or feature state is bad.
            return None

        thread = frappe.get_doc(
            {
                "doctype": "Raven Channel",
                "channel_name": self.name,
                "type": "Private",
                "is_thread": 1,
                "is_ai_thread": 1,
                "is_dm_thread": 1,
                "thread_bot": bot.name,
            }
        ).insert()
        self.is_thread = 1
        self.save()
        from raven.ai.ai import publish_ai_thread_created_event

        publish_ai_thread_created_event(self, self.channel_id)
        # Initial parent-DM questions bypass the ordinary managed-thread hook.
        # Persist any exact-batch selection before creating their first handoff.
        capture_library_selection_for_source(self)
        enqueue_verified_handoff(
            channel_id=thread.name,
            user=self.owner,
            question_id=self.name,
            question=_text(self),
            source=self,
            source_revision=1,
        )
        return None
