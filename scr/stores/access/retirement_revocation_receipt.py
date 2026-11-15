"""Signed ADMIN revocation acknowledgement for a committed retirement event."""
from hashlib import sha256
from fastapi import HTTPException, Request
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from scr.DB.models.base import utc_timestamp
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.integrations.service_auth import require_service_request
from scr.shared.service_auth import ServicePurpose
from scr.shared.retirement_contract import RetirementOperationConflict, RetirementSubjectRace
from scr.DB.identity_write_guard import lock_retirement_subject
from scr.stores.access.retirement_operation import start_retirement


async def receive_oauth_revocation(request: Request, *, session_factory, expected_site: str):
    """Authenticate the exact body and atomically bind the operation and receipt.

    The sender is responsible for revoking OAuth and committing its outbox under
    the pinned User lock before signing. This receiver cannot prove that step.
    """
    settings = getattr(request.app.state, "raven_service_auth_settings", None)
    if getattr(settings, "mode", None) != "signed":
        raise HTTPException(status_code=503, detail="signed_service_auth_required")
    await require_service_request(request, purpose=ServicePurpose.ADMIN,
                                  expected_site=expected_site, legacy_token=None,
                                  require_owner_channel=False)
    try:
        body = await request.json()
    except ValueError as error:
        raise HTTPException(status_code=400, detail="invalid_revocation_receipt") from error
    fields = {"site", "owner_user_id", "identity_epoch", "reference", "state"}
    if (not isinstance(body, dict) or set(body) != fields
            or any(not isinstance(body[k], str) for k in fields)
            or body["site"] != expected_site or body["state"] != "oauth_revoked"):
        raise HTTPException(status_code=400, detail="invalid_revocation_receipt")
    await run_in_threadpool(_record_revocation, session_factory, body)
    return {"status": "revocation_acknowledged", "reference": body["reference"],
            "body_sha256": sha256(await request.body()).hexdigest()}


def _record_revocation(session_factory, body):
    """Keep blocking SQL out of the ASGI event loop."""
    try:
        with session_factory.begin() as session:
            operation = start_retirement(session, reference=body["reference"], site=body["site"],
                                         owner_user_id=body["owner_user_id"], identity_epoch=body["identity_epoch"])
            subject = lock_retirement_subject(session, site=operation.site, owner_user_id=operation.owner_user_id)
            if subject.active_reference != operation.reference or operation.state == "complete":
                raise RetirementOperationConflict("retirement subject fence unavailable")
            receipt = session.get(RetirementCacheDrain, operation.reference, with_for_update=True)
            if receipt is None:
                session.add(RetirementCacheDrain(reference=operation.reference,
                                                 revoked_at=session.scalar(select(utc_timestamp()))))
    except RetirementSubjectRace as error:
        raise HTTPException(status_code=503, detail="retirement_retry") from error
    except RetirementOperationConflict as error:
        raise HTTPException(status_code=409, detail="retirement_binding_conflict") from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail="invalid_revocation_receipt") from error
    except Exception as error:
        raise HTTPException(status_code=503, detail="revocation_unavailable") from error
