"""Real commit/rollback/savepoint semantics on the guarded MariaDB fixture."""
from hashlib import sha256
from uuid import uuid4

from sqlalchemy.orm import sessionmaker

from scr import operational_metrics as metrics
from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.models.rag_chat_job import RagChatJob
from scr.stores.access.backend_client import StudentAccessContext
from scr.telemetry.sqlalchemy_metrics import install_job_metrics


def test_only_committed_job_changes_increment_and_rollback_is_not_a_transition(migrated_native_schema, monkeypatch):
    collector = metrics.StageMetrics()
    monkeypatch.setattr(metrics, "_metrics", collector)
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    install_job_metrics(factory, lambda: {"trace_id": "a" * 32}, enabled=metrics.metrics_active, observe=metrics.observe_job_transition)
    # Installing twice must not double-count a transition.
    install_job_metrics(factory, lambda: {}, enabled=metrics.metrics_active, observe=metrics.observe_job_transition)
    job_id = uuid4()
    def sample(previous, current):
        return collector.registry.get_sample_value("rag_job_transitions_total", {
            "kind": "answer", "from": previous, "to": current, "failure_kind": "none",
        }) or 0
    def accept(session):
        return RagChatJobRepository(session).accept_native_answer_in_transaction(
            access=StudentAccessContext("synthetic.student@example.invalid", "student", ()),
            job_id=job_id, site="synthetic.test", channel_id=f"obs-{job_id.hex}",
            question_message_id=f"source-{job_id.hex}", source_revision=1, question="synthetic question",
            question_digest=sha256(b"synthetic question").hexdigest(), raven_reply_message_id=None,
            global_queue_limit=10_000, owner_queue_limit=10_000,
        )
    with factory.begin() as session:
        accept(session)
        session.flush()
        assert sample("none", "pending") == 0
    assert sample("none", "pending") == 1
    with factory.begin() as session:
        accept(session)
    assert sample("none", "pending") == 1, "idempotent acceptance is not a state change"
    with factory.begin() as session:
        job = session.get(RagChatJob, job_id)
        job.state = "processing"
        session.flush()
        assert sample("pending", "processing") == 0
    assert sample("pending", "processing") == 1
    with factory() as session:
        job = session.get(RagChatJob, job_id)
        job.state = "generating"
        session.flush()
        session.rollback()
    assert sample("processing", "generating") == 0
    with factory.begin() as session:
        job = session.get(RagChatJob, job_id)
        nested = session.begin_nested()
        job.state = "generating"
        session.flush()
        nested.rollback()
    assert sample("processing", "generating") == 0
    with factory.begin() as session:
        job = session.get(RagChatJob, job_id)
        with session.begin_nested():
            job.state = "generating"
            session.flush()
        assert sample("processing", "generating") == 0
    assert sample("processing", "generating") == 1
