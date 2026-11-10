"""The mobile assistant's conversation identifiers (WS3, 2026-10-29).

The mobile API (``scr/integrations/assistant_mobile/``) has no Raven channel:
a student asks from the ``eye_college`` mobile app with an OAuth bearer
token.  Its questions still go through the one acceptance use case and the
one durable job ledger (``rag_chat_jobs``), so each mobile conversation needs
a channel id and each question a message id, both deterministic:

* ``mobile_channel_id(site, owner, course)`` -- the student's default
  conversation in one LMS course.  ``mobile:`` plus a SHA-256 of a canonical
  JSON array.  With a ``conversation_id`` (W6, 2026-11-05: the app's UUID of
  a new conversation, like a Raven thread) the array also carries it, so each
  conversation of the course is a channel of its own with its own history;
  without one the id is exactly the earlier one.
* ``mobile_general_channel_id(site, owner, conversation_id)`` -- 2026-11-10:
  a question with no course (``material: none`` or images) goes to the
  student's general conversation.  Its array starts with another tag
  (``mobile-general-conversation-v1``), so no course name -- not even one
  called ``general`` -- can give the same id; without a ``conversation_id``
  it is the student's default general conversation.
* ``mobile_message_id(request_id)`` -- the client's UUIDv4 ``request_id``, so
  one student's same ``request_id`` is the same job id (the channel binds the
  student).

Every id in this family starts with ``mobile:``.  A Raven channel name never
does (Raven names a DM ``"<user> _ <user>"`` and other channels by slug; the
inbox accepts only DMs), so ``is_mobile_channel`` is the one predicate the
dispatcher's delivery, its history and the Raven inbox reconciler use to tell
a mobile job from a Raven one.  Pure: no I/O, no first-party import.
"""

from __future__ import annotations

import json
from hashlib import sha256
from uuid import UUID

__all__ = [
    "MOBILE_ASSISTANT_BOT_ID",
    "MOBILE_CHANNEL_PREFIX",
    "is_mobile_channel",
    "mobile_channel_id",
    "mobile_general_channel_id",
    "mobile_message_id",
]

#: The prefix of every mobile channel and message id.
MOBILE_CHANNEL_PREFIX = "mobile:"
#: The ``assigned_bot_id`` every mobile source carries (there is no Raven bot).
MOBILE_ASSISTANT_BOT_ID = "mobile-assistant"


def is_mobile_channel(channel_id: object) -> bool:
    """Whether ``channel_id`` names a mobile conversation."""

    return isinstance(channel_id, str) and channel_id.startswith(MOBILE_CHANNEL_PREFIX)


def mobile_channel_id(site: str, owner_user_id: str, course: str, conversation_id: str | None = None) -> str:
    """The deterministic conversation of one student and one LMS course (and one ``conversation_id``)."""

    for name, value in (("site", site), ("owner_user_id", owner_user_id), ("course", course)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"mobile channel {name} is invalid")
    parts = ["mobile-conversation-v1", site, owner_user_id, course]
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not conversation_id:
            raise ValueError("mobile channel conversation_id is invalid")
        parts.append(conversation_id)
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return MOBILE_CHANNEL_PREFIX + sha256(raw.encode("utf-8")).hexdigest()


def mobile_general_channel_id(site: str, owner_user_id: str, conversation_id: str | None = None) -> str:
    """The deterministic general (course-less) conversation of one student (and one ``conversation_id``)."""

    for name, value in (("site", site), ("owner_user_id", owner_user_id)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"mobile channel {name} is invalid")
    parts = ["mobile-general-conversation-v1", site, owner_user_id]
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not conversation_id:
            raise ValueError("mobile channel conversation_id is invalid")
        parts.append(conversation_id)
    raw = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return MOBILE_CHANNEL_PREFIX + sha256(raw.encode("utf-8")).hexdigest()


def mobile_message_id(request_id: UUID) -> str:
    """The question's message id: the client's ``request_id`` (a UUID)."""

    if not isinstance(request_id, UUID):
        raise ValueError("mobile request_id must be a UUID")
    return MOBILE_CHANNEL_PREFIX + str(request_id)
