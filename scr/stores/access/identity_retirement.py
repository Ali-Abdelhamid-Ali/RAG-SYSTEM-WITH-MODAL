"""The one caller that acts on a retired identity, and its audit record.

Why this exists
---------------
Our tables used to carry fourteen foreign keys into the university's
``tabUser``.  Nine were ``ON DELETE CASCADE``: when the university deleted one
of its own users, our rows vanished with no record and no code anyone could
point at.  Those keys are gone -- our schema lives in our own database -- and
``scr.DB.migration.purge_retired_identity`` reproduces the three former
``ON DELETE`` rules explicitly, in our database, with a report.

Until something called it, orphaned rows accumulated indefinitely.  This is
that caller.

Two rules it must not bend
--------------------------
1. **Only an API-confirmed retirement.**  A retirement is never inferred from
   the absence of a row in a database we do not read.  Absence of evidence is
   not evidence of retirement, and a wrong inference here deletes a real
   student's data.  ``RetirementConfirmation`` can only be built from a
   verified request that arrived at *our* API and that says, in as many words,
   that the identity is retired.  Nothing in this module queries Raven to
   *ask* whether somebody still exists.

2. **The report is the audit record.**  Every application logs the mapping
   ``purge_retired_identity`` returns, including its ``retained.*`` entries --
   the rows the project deliberately keeps because their foreign key was
   ``RESTRICT`` and ``RESTRICT`` meant "this must never be lost": library
   provenance.  Losing the report would recreate the silent cascade this
   replaced.

What a retirement covers since M8.2 (2026-10-12)
------------------------------------------------
The owner's decision to keep only product data in the database dropped
``model_runs``, ``chat_events``, ``training_examples`` and
``rag_library_audit``; their rows are no longer in the registry, so a purge
now covers ``rag_chat_jobs``, ``retrieval_results``, ``message_feedback``,
``user_memory_facts`` and the student's private ``rag_library_resources``.
The model calls, UI events and library audit that those tables used to hold
are traced to LangSmith (and structured logs), outside this database: this
endpoint does not reach them, and erasing a retired student from LangSmith is
an operational step on that service, not something this purge can do.

Nothing here logs a student-identifying value
---------------------------------------------
The subject of every log line is the *confirmation reference*, an opaque
operator-side identifier.  Its format is constrained (ASCII, no ``@``, no
whitespace) precisely so that an identity cannot be smuggled into a log line
through that field.  The identity itself, the counts' subject, is never
logged, and neither is it echoed in any error response.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from scr.DB.migration import purge_retired_identity
from scr.DB.validation import validate_access_user_id
from scr.integrations.service_auth import require_service_request
from scr.shared.service_auth import ServicePurpose

logger = logging.getLogger("rag.identity.retirement")

# The literal the request body has to carry.  A retirement is an assertion
# somebody made, not a value we derive, so there is exactly one accepted
# spelling and no default.
RETIRED_STATE = "retired"

# An opaque operator-side reference.  The character class is the guarantee
# that this field cannot carry an email address, a name, or free text into a
# log line: no ``@``, no whitespace, no non-ASCII.
_CONFIRMATION_REFERENCE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{7,63}\Z")

IDENTITY_RETIREMENT_PATH = "/v1/admin/identity-retirements"


class RetirementNotConfirmed(ValueError):
    """The caller did not present an API-confirmed retirement."""


@dataclass(frozen=True, slots=True)
class RetirementConfirmation:
    """A retirement this API was told about, in a form it can act on.

    Construction is the gate.  A dict, a bare string, a boolean, or a
    confirmation whose state is anything but ``"retired"`` cannot become one of
    these, so ``apply_confirmed_identity_retirement`` cannot be reached with
    an unconfirmed subject.
    """

    user_id: str
    confirmation_reference: str
    confirmed_at: datetime

    def __post_init__(self) -> None:
        try:
            validate_access_user_id(self.user_id)
        except ValueError as error:
            # Same rule as every stored identity: ``utf8mb4_unicode_ci``
            # ignores trailing spaces, so ``"student "`` and ``"student"``
            # index as one row and compare as two Python strings.  A retirement
            # that purged by the wrong spelling would delete the wrong rows or
            # none at all.
            raise RetirementNotConfirmed("retired identity is invalid") from error
        if not _CONFIRMATION_REFERENCE.match(self.confirmation_reference):
            raise RetirementNotConfirmed("retirement confirmation reference is invalid")
        if (
            not isinstance(self.confirmed_at, datetime)
            or self.confirmed_at.tzinfo is None
            or self.confirmed_at.utcoffset() is None
        ):
            raise RetirementNotConfirmed("retirement confirmation time is invalid")


def confirmation_from_api_payload(payload: Any) -> RetirementConfirmation:
    """Build a confirmation from one verified API request body, or refuse.

    The ``state`` field is required and must be exactly ``"retired"``.  There
    is deliberately no inference: a payload that merely fails to mention the
    identity, or that reports any other state, is refused rather than treated
    as a retirement.
    """

    if not isinstance(payload, dict):
        raise RetirementNotConfirmed("retirement confirmation is invalid")
    user_id = payload.get("user_id")
    reference = payload.get("confirmation_reference")
    state = payload.get("state")
    if not isinstance(user_id, str) or not isinstance(reference, str) or state != RETIRED_STATE:
        raise RetirementNotConfirmed("retirement confirmation is invalid")
    return RetirementConfirmation(
        user_id=user_id,
        confirmation_reference=reference,
        confirmed_at=datetime.now(UTC),
    )


def apply_confirmed_identity_retirement(
    *,
    session_factory: Any,
    confirmation: RetirementConfirmation,
) -> dict[str, int]:
    """Apply this project's retention rules once, atomically, and log the report.

    Returns the mapping ``purge_retired_identity`` produced:
    ``{"<table>.<column>": rows_affected}`` for every rule that moved rows,
    plus ``retained.<table>.<column>`` for every row deliberately kept.
    """

    if not isinstance(confirmation, RetirementConfirmation):
        # Not a defensive nicety: this is the only thing standing between a
        # caller's guess and a ``DELETE``.
        raise RetirementNotConfirmed("retirement confirmation is invalid")
    with session_factory() as session:
        report = purge_retired_identity(session, confirmation.user_id)
        session.commit()
    # The audit record the silent cascade never produced.  Subject is the
    # opaque confirmation reference; the identity is deliberately absent.
    logger.info(
        "identity_retirement_applied confirmation=%s rules=%d report=%s",
        confirmation.confirmation_reference,
        len(report),
        json.dumps(report, sort_keys=True, ensure_ascii=True),
    )
    return report


identity_retirement_router = APIRouter()


@identity_retirement_router.post(
    IDENTITY_RETIREMENT_PATH,
    tags=["admin-identity"],
    operation_id="apply_identity_retirement",
    summary="Apply this project's retention rules for one API-confirmed retired identity",
)
async def apply_identity_retirement(request: Request) -> dict[str, Any]:
    """Act on a retirement confirmed through this API, and nowhere else.

    The body is read and validated by hand rather than through a response
    model: a FastAPI validation error echoes the offending input, and the
    offending input here is a student identity.
    """

    settings = getattr(request.app.state, "raven_chat_settings", None)
    site = getattr(settings, "site", None)
    session_factory = getattr(request.app.state, "raven_chat_session_factory", None)
    if not isinstance(site, str) or not site or not callable(session_factory):
        raise HTTPException(status_code=404, detail="not_found")
    auth = getattr(request.app.state, "raven_service_auth_settings", None)
    signed = getattr(auth, "mode", None) == "signed"
    admin = getattr(request.app.state, "raven_analytics_admin_settings", None)
    await require_service_request(
        request,
        purpose=ServicePurpose.ADMIN,
        expected_site=site,
        legacy_token=None if signed else getattr(admin, "token", None),
        require_owner_channel=False,
    )
    try:
        payload = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400, detail="invalid_retirement_confirmation") from error
    try:
        confirmation = confirmation_from_api_payload(payload)
    except RetirementNotConfirmed as error:
        # No identity, and no echo of the rejected value, reaches this response.
        raise HTTPException(status_code=400, detail="invalid_retirement_confirmation") from error
    try:
        report = await run_in_threadpool(
            apply_confirmed_identity_retirement,
            session_factory=session_factory,
            confirmation=confirmation,
        )
    except RetirementNotConfirmed as error:
        raise HTTPException(status_code=400, detail="invalid_retirement_confirmation") from error
    except Exception as error:
        logger.error(
            "identity_retirement_failed confirmation=%s error_type=%s",
            confirmation.confirmation_reference,
            type(error).__name__,
        )
        raise HTTPException(status_code=503, detail="identity_retirement_unavailable") from error
    return {
        "status": "applied",
        "confirmation_reference": confirmation.confirmation_reference,
        "report": report,
    }


@dataclass(frozen=True, slots=True)
class AdminBearerSettings:
    """The development-mode administrator bearer token, and nothing else.

    Until M8.2 (2026-10-12) ``RavenAnalyticsAdminSettings`` held it, together
    with the analytics reviewer and cursor secret, and this route borrowed it.
    Those routes were removed with ``model_runs``/``training_examples``; the
    token is the only part another route still reads (this one, and the
    ``ADMIN`` purpose check in ``scr/integrations/service_auth.py``).  It is
    installed on the same ``app.state`` name so neither reader changed.

    Signed mode never reads a bearer: it returns ``None`` there.  The token is
    never echoed.
    """

    token: str

    def __repr__(self) -> str:
        return "AdminBearerSettings(token=<redacted>)"

    @classmethod
    def from_environment(cls) -> "AdminBearerSettings | None":
        if os.getenv("RAVEN_SERVICE_AUTH_MODE", "signed").strip().lower() == "signed":
            return None
        token = os.getenv("RAVEN_ANALYTICS_ADMIN_TOKEN", "").strip()
        if not token:
            return None
        if len(token) < 32 or any(ch in token for ch in "\r\n"):
            raise RuntimeError("administrator bearer token settings are invalid")
        return cls(token=token)


def install_admin_bearer_settings(app: Any) -> None:
    """Install the administrator bearer (development mode only) on app state."""

    app.state.raven_analytics_admin_settings = AdminBearerSettings.from_environment()


def install_identity_retirement_route(app: Any) -> None:
    """Mount the one endpoint that can retire an identity."""

    app.include_router(identity_retirement_router)
