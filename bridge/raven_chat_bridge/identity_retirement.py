"""The one producer of an API-confirmed identity retirement.

Why this lives in the bridge app
--------------------------------
``scr/stores/access/identity_retirement.py`` is already the caller: an
ADMIN-signed ``POST /v1/admin/identity-retirements`` whose
``RetirementConfirmation`` can only be built from a body that says, in as many
words, ``state == "retired"``.  Nothing produced that body.  The only place
that can honestly say a university user is gone is the university's own
application, at the moment it deletes the row -- so the producer is a
``doc_events`` hook in this standalone app.  Raven's own source is not
touched, no university data is written, and the three existing Raven patches
are left alone.

Three rules this hook must not bend
-----------------------------------
1. **It can never fail the university's own delete.**  Fourteen foreign keys
   into ``tabUser`` were removed, three of them ``ON DELETE RESTRICT``, exactly
   so our rows can no longer refuse the university's deletion of their own
   user.  A hook that raised would reintroduce that failure mode through the
   application layer instead of the schema.  Every error here is therefore
   swallowed: the worst outcome is that no confirmation is sent, which means no
   purge, which is the safe default.

2. **It can never fire for a delete that did not happen.**  ``after_delete``
   runs inside the still-open transaction; a rollback leaves the user in place.
   ``enqueue_after_commit=True`` is what binds the confirmation to the commit,
   so a rolled-back delete produces no confirmation and therefore no purge of a
   student who still exists.  This is the whole reason the HTTP call is not
   made inline.

3. **It is off unless a deployment deliberately enables it.**  The receiving
   endpoint deletes rows, so absence of configuration means no confirmation.

Nothing here logs an identity
-----------------------------
The only subject written to a log line is the confirmation reference, which is
generated from a UTC timestamp and ``secrets.token_hex`` and is *not derived
from the identity in any way* -- not even as a hash.  The API side constrains
that field to ``[A-Za-z0-9][A-Za-z0-9._:-]{7,63}`` precisely so an identity
cannot be smuggled into the one field that does get logged; a reference
derived from the subject would satisfy the character class and defeat its
purpose.  The user id travels only in the signed request body and in the
background-job arguments the bridge already uses for the chat handoff.
"""

from __future__ import annotations

from . import pilot_scope

import json
import logging
import secrets
from datetime import UTC, datetime

import frappe
import requests

from .events import _queue_name, _service_url
from .service_auth import BridgeServiceAuthError, json_bytes, service_purpose, signed_headers
from .transport_tls import bridge_tls_verify

# Frozen with the API: an RFC 9421 signature covers the request target, so a
# path rename here is a synchronised change with
# ``scr/stores/access/identity_retirement.IDENTITY_RETIREMENT_PATH``.
IDENTITY_RETIREMENT_PATH = "/v1/admin/identity-retirements"
# The one accepted spelling.  The API refuses anything else -- including a
# payload that merely fails to mention the identity, or reports ``missing``,
# ``not_found`` or ``disabled`` -- because absence of evidence is never
# evidence of retirement.
RETIRED_STATE = "retired"

_REFERENCE_PREFIX = "ravenret"
_MAX_USER_ID_LENGTH = 140
_CONFIRMATION_TIMEOUT_SECONDS = (5, 15)
_JOB_TIMEOUT_SECONDS = 60
_LOGGER_NAME = "raven_chat_bridge.identity_retirement"


def confirm_user_retirement(doc, method=None) -> None:
    """``after_delete`` on ``User``: queue one confirmation, and never raise."""

    try:
        if not retirement_confirmation_enabled():
            return
        user_id = _user_id(doc)
        reference = confirmation_reference()
        frappe.enqueue(
            "raven_chat_bridge.identity_retirement.post_retirement_confirmation",
            queue=_queue_name(),
            # The commit barrier. Without it a rolled-back delete would still
            # confirm a retirement and purge a student who still exists.
            enqueue_after_commit=True,
            job_name=f"raven-identity-retirement:{reference}",
            user_id=user_id,
            confirmation_reference=reference,
            timeout=_JOB_TIMEOUT_SECONDS,
        )
    except Exception:
        # Rule 1. The university's delete completes regardless of anything
        # that goes wrong on our side.
        _record(reference=None, outcome="not_queued")


def post_retirement_confirmation(*, user_id: str, confirmation_reference: str) -> None:
    """Post exactly one ADMIN-signed confirmation for a committed deletion."""

    try:
        if not retirement_confirmation_enabled():
            return
        reference = _reference_text(confirmation_reference)
        body = json_bytes(
            {
                "user_id": _user_text(user_id),
                "confirmation_reference": reference,
                "state": RETIRED_STATE,
            }
        )
        url = f"{_service_url()}{IDENTITY_RETIREMENT_PATH}"
    except Exception:
        _record(reference=None, outcome="invalid")
        return
    try:
        headers = signed_headers(
            method="POST",
            url=url,
            purpose=service_purpose("admin"),
            site=_site(),
            # The ADMIN endpoint is not owner-scoped, and the retired identity
            # must not become a routing claim: a claim is a header, and a
            # header is the kind of thing a proxy writes to an access log.
            owner_user_id=None,
            channel_id=None,
            body=body,
        )
    except BridgeServiceAuthError:
        _record(reference=reference, outcome="unsigned")
        return
    except Exception:
        # Broad on purpose, and not for rule 1: this body runs in a background
        # worker, so an escaping exception would not fail the delete -- it
        # would be written to Frappe's own Error Log *together with this job's
        # arguments*, and one of those arguments is the retired identity.
        # Swallowing it is what keeps an identity out of a log line.
        _record(reference=reference, outcome="unsigned")
        return
    try:
        response = requests.post(
            url, headers=headers, data=body, timeout=_CONFIRMATION_TIMEOUT_SECONDS, allow_redirects=False, verify=bridge_tls_verify()
        )
    except requests.RequestException:
        # Not retried here. A retry loop around a DELETE-bearing endpoint is a
        # worse failure than a missed purge, and the API is idempotent only in
        # the sense that a second purge finds nothing left to do.
        _record(reference=reference, outcome="unreachable")
        return
    try:
        _record(reference=reference, outcome=f"http_{int(response.status_code)}")
    except Exception:
        return


def retirement_confirmation_enabled() -> bool:
    if pilot_scope.enabled():
        return False
    """Return true only for an explicit opt-in, never by absence."""

    return frappe.conf.get("raven_chat_bridge_identity_retirement_enabled") is True


def confirmation_reference() -> str:
    """Return one opaque reference that cannot carry or reveal an identity.

    Deliberately *not* derived from the subject -- not by concatenation, not
    by hashing.  A hash would still satisfy the API's character class while
    turning every log line into a stable per-identity correlator, which is
    the thing the character class exists to prevent.  The UTC timestamp gives
    an operator the ordering they need, and ``secrets.token_hex`` gives
    uniqueness; neither depends on who was retired.
    """

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{_REFERENCE_PREFIX}.{stamp}.{secrets.token_hex(8)}"


def _user_id(doc) -> str:
    name = doc.get("name") if isinstance(doc, dict) else getattr(doc, "name", None)
    return _user_text(name)


def _user_text(value) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_USER_ID_LENGTH
        or value != value.strip()
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        # The rejected value is never echoed, here or anywhere downstream.
        raise frappe.ValidationError("Raven retired identity is invalid")
    return value


def _reference_text(value) -> str:
    """Re-check the reference before it reaches a log line or the wire."""

    if (
        not isinstance(value, str)
        or not 8 <= len(value) <= 64
        or not value[0].isascii()
        or not value[0].isalnum()
        or any(
            not (character.isascii() and (character.isalnum() or character in "._:-"))
            for character in value
        )
    ):
        raise frappe.ValidationError("Raven retirement confirmation reference is invalid")
    return value


def _site() -> str:
    value = getattr(getattr(frappe, "local", None), "site", None)
    if not isinstance(value, str) or not value:
        raise frappe.ValidationError("Raven site identity is unavailable")
    return value


def _logger() -> logging.Logger:
    logger = logging.getLogger(_LOGGER_NAME)
    if not any(getattr(handler, "_raven_bridge_retirement", False) for handler in logger.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler._raven_bridge_retirement = True  # type: ignore[attr-defined]
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    return logger


def _record(*, reference: str | None, outcome: str) -> None:
    """Emit the audit line. Subject is the reference; never the identity."""

    try:
        payload = {"outcome": outcome}
        if reference is not None:
            payload["confirmation"] = _reference_text(reference)
        _logger().info(
            "raven_bridge_identity_retirement %s",
            json.dumps(payload, separators=(",", ":"), sort_keys=True),
        )
    except Exception:
        return
