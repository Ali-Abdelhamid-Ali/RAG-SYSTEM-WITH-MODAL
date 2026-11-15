"""Durable waiting period after signed OAuth revocation acknowledgement."""
from datetime import timedelta
from sqlalchemy import select
from scr.DB.models.base import utc_timestamp
from scr.DB.models.retirement_cache_drain import RetirementCacheDrain
from scr.shared.mobile_cache_policy import MAX_POSITIVE_CACHE_SECONDS
from scr.stores.access.retirement_operation import RetirementOperationConflict


def advance_cache_expiry(session_factory, *, reference, barrier_token):
    """Start once under exclusive barrier, then wait using the database clock.

    The extra second covers second-resolution database clocks. Every participating
    cache writer must run this version and share the same filesystem barrier.
    """
    if (getattr(barrier_token, "fd", None) is None or
            getattr(barrier_token, "retirement_reference", None) != reference):
        raise RetirementOperationConflict("exclusive retirement barrier required")
    with session_factory.begin() as session:
        receipt = session.get(RetirementCacheDrain, reference, with_for_update=True)
        if receipt is None:
            return "revocation_ack_pending"
        now = session.scalar(select(utc_timestamp()))
        if receipt.started_at is None:
            receipt.started_at = now
            receipt.not_before = now + timedelta(seconds=MAX_POSITIVE_CACHE_SECONDS + 1)
            return "cache_expiry_pending"
        if receipt.not_before is None:
            raise RetirementOperationConflict("cache expiry receipt is invalid")
        return "cache_expired" if now >= receipt.not_before else "cache_expiry_pending"
