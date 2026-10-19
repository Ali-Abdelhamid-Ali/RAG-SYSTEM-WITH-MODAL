"""Bounded derivative retention; retired data never receives a fresh row TTL."""
import logging
import os
from datetime import datetime, timedelta, timezone

from prometheus_client import Counter
from sqlalchemy import MetaData, Table, delete, inspect, select, true

from scr.DB.crud.jobs import RagChatJobRepository, db_now
from scr.DB.models.rag_library import RagLibraryJob

LOGGER = logging.getLogger('rag.api')
RETENTION = Counter('assistant_retired_retention_total', 'Retired retention outcomes', ('table', 'reason'))
# These are the real v1 model/migration columns, not a generic created_at.
RETIRED_CLOCKS = {
    'retired_v1_message_feedback': 'created_at',
    'retired_v1_retrieval_results': 'recorded_at',
    'retired_v1_rag_student_feedback_events': 'created_at',
    'retired_v1_user_memory_facts': None,
}


def retirement_time():
    """Deployment supplies the actual cutover instant, never the revision date.

    Memory has no reliable creation clock (approved_at can be NULL). Its whole
    frozen archive expires 30 days after cutover. Without that evidence, skip
    explicitly and alert via metrics; do not fabricate a migration timestamp.
    """
    value = os.getenv('ASSISTANT_V2_MIGRATED_AT', '')
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            return None
        return instant.astimezone(timezone.utc).replace(tzinfo=None)
    except ValueError:
        return None


def sweep_retired(session, now):
    available = set(inspect(session.connection()).get_table_names())
    cutoff = now - timedelta(days=30)
    for name, clock in RETIRED_CLOCKS.items():
        if name not in available:
            continue
        if clock is None:
            migrated = retirement_time()
            reason = 'migration_timestamp_missing' if migrated is None else 'migration_window_open'
            if migrated is None or migrated > cutoff:
                RETENTION.labels(name, reason).inc()
                LOGGER.warning('assistant_retired_retention table=%s reason=%s', name, reason)
                continue
        # Reflect the real archive's PK/types, including UUIDs. Select a bounded
        # ID batch first: MySQL does not support LIMIT inside an IN subquery.
        archive = Table(name, MetaData(), autoload_with=session.connection())
        predicate = archive.c[clock] <= cutoff if clock else true()
        ids = list(session.scalars(select(archive.c.id).where(predicate).order_by(archive.c.id)
                                  .limit(1000).with_for_update(skip_locked=True)))
        if ids:
            session.execute(delete(archive).where(archive.c.id.in_(ids)))
        RETENTION.labels(name, 'purged').inc(len(ids))


def sweep(session_factory):
    with session_factory.begin() as session:
        RagChatJobRepository(session).expire()
        now = db_now(session)
        for row in session.scalars(select(RagLibraryJob).where(RagLibraryJob.v2_expires_at <= now, RagLibraryJob.state != 'expired').with_for_update(skip_locked=True).limit(100)):
            row.v2_bytes = None
            row.v2_catalog_json = None
            row.v2_nonce = None
            row.v2_key_id = None
            row.state = 'expired'
            row.lease_fence += 1
    # Archive errors cannot roll back current v2 expiry work.
    with session_factory.begin() as session:
        sweep_retired(session, db_now(session))
