"""Bounded retention sweep entry point for the Host3 maintenance schedule."""
from datetime import timedelta

from sqlalchemy import inspect, select, text

from scr.DB.crud.jobs import RagChatJobRepository, db_now
from scr.DB.models.rag_library import RagLibraryJob


def sweep(session_factory):
    with session_factory.begin() as session:
        RagChatJobRepository(session).expire()
        now = db_now(session)
        for row in session.scalars(select(RagLibraryJob).where(RagLibraryJob.v2_expires_at <= now, RagLibraryJob.state != "expired").with_for_update(skip_locked=True).limit(100)):
            row.v2_bytes = None
            row.v2_catalog_json = None
            row.v2_nonce = None
            row.v2_key_id = None
            row.state = "expired"
            row.lease_fence += 1
        # Reversible retirement keeps the original creation time. Archive
        # copies do not acquire a fresh retention period at cutover.
        if session.bind.dialect.name in {"mysql", "mariadb"}:
            archives = (
                "retired_v1_message_feedback", "retired_v1_retrieval_results",
                "retired_v1_user_memory_facts", "retired_v1_rag_student_feedback_events",
            )
            available = set(inspect(session.connection()).get_table_names())
            for name in archives:
                if name in available:
                    session.execute(text(f"DELETE FROM {name} WHERE created_at <= :cutoff LIMIT 1000"),
                                    {"cutoff": now - timedelta(days=30)})
