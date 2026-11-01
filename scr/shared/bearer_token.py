"""Parse ``Authorization: Bearer <token>`` (review-fix-a; platform, no I/O).

One parser for every route that authenticates a student's own Frappe OAuth
token: the mobile API (``scr/integrations/assistant_mobile/routes.py``), the
token check (``assistant_mobile/auth.py``) and the chat routes in bearer mode
(``scr/integrations/chat_access.py``).  It decides only the header's shape;
the token is checked by Frappe (``frappe.auth.get_logged_user``).  The token
never reaches an exception.
"""

from __future__ import annotations

__all__ = ["MAX_BEARER_TOKEN_LENGTH", "BearerTokenMalformed", "bearer_token"]

#: Longer than any Frappe OAuth access token; a longer value is refused unread.
MAX_BEARER_TOKEN_LENGTH = 4_096


class BearerTokenMalformed(ValueError):
    """No ``Bearer`` scheme, an empty token, or one with a byte outside visible ASCII."""


def bearer_token(authorization: str | None) -> str:
    """The token of an ``Authorization: Bearer <token>`` header, or ``BearerTokenMalformed``."""

    if not isinstance(authorization, str):
        raise BearerTokenMalformed("no bearer token")
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if (
        scheme.lower() != "bearer"
        or not token
        or len(token) > MAX_BEARER_TOKEN_LENGTH
        or any(ord(character) < 33 or ord(character) > 126 for character in token)
    ):
        raise BearerTokenMalformed("malformed bearer token")
    return token
