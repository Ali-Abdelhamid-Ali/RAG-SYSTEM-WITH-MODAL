"""The schema of Frappe's OAuth token introspection answer (2026-11-02).

``POST /api/method/frappe.integrations.oauth2.introspect_token`` (Frappe 16)
answers ``{"active", "client_id", "trusted_client", "exp", "scope"}`` for a
known token, plus ``sub``, ``email`` and other OpenID claims when the scope
holds ``openid``; an unknown token is ``{"active": false}`` with HTTP 200.
``active`` only means "not revoked": it says nothing about ``exp`` or whether
the user is enabled, so the caller checks ``exp`` itself and asks
``get_logged_user`` for the rest.

Only the fields the bearer check needs are kept; any other claim is dropped
on purpose (no name, picture or roles is held).  A field of the wrong type
fails validation (``FrappeProtocolError`` at the client), never a grant.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, StrictBool, StrictInt, StrictStr, ValidationError, field_validator

from scr.integrations.frappe_rest.errors import FrappeProtocolError

__all__ = ["TokenIntrospection", "parse_token_introspection"]

_MAX_TEXT = 255


class TokenIntrospection(BaseModel):
    """The validated, minimal introspection result (frozen)."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    active: StrictBool
    client_id: StrictStr | None = None
    exp: StrictInt | None = None
    scope: StrictStr | None = None
    email: StrictStr | None = None

    @field_validator("client_id", "email")
    @classmethod
    def _bounded(cls, value: str | None) -> str | None:
        if value is not None and (not value or len(value) > _MAX_TEXT or value != value.strip()):
            raise ValueError("introspection text field is invalid")
        return value

    @field_validator("exp", mode="before")
    @classmethod
    def _whole_seconds(cls, value: Any) -> Any:
        # Frappe may send ``exp`` as a float of whole seconds; a bool is never a time.
        if isinstance(value, float) and value.is_integer():
            return int(value)
        return value


def parse_token_introspection(body: Mapping[str, Any]) -> TokenIntrospection:
    """The introspection answer, top level or (defensively) under ``message``."""

    payload: Any = body
    if "active" not in body and isinstance(body.get("message"), Mapping):
        payload = body["message"]
    try:
        return TokenIntrospection.model_validate(dict(payload))
    except (ValidationError, TypeError, ValueError):
        # The validation text could echo claim values: fixed text only.
        raise FrappeProtocolError("Frappe introspection response is invalid") from None
