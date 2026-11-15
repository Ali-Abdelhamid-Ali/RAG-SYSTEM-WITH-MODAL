"""Migration contract for fenced native terminal decision metadata."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import inspect, text


ROOT = Path(__file__).resolve().parents[3]


def _module():
    spec = importlib.util.spec_from_file_location(
        "native_answer_decision_migration",
        ROOT / "alembic/versions/20261007_native_answer_decision.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_native_answer_decision_migration_is_additive_and_project_scoped() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == (
        "20261007_answer_decision", "20261006_library_select",
    )


@pytest.mark.non_rag_mariadb
def test_native_answer_decision_column_is_nullable_text_at_current_head(migrated_native_schema) -> None:
    """Historical rows may stay null; new fenced writes have a bounded TEXT slot."""
    with migrated_native_schema.connect() as connection:
        column = {
            item["name"]: item for item in inspect(connection).get_columns("rag_chat_jobs")
        }["answer_decision_json"]
        revision = connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one()
        expected_type = str(
            __import__("scr.DB.models.rag_chat_job", fromlist=["RagChatJob"])
            .RagChatJob.__table__.c.answer_decision_json.type.compile(dialect=connection.dialect)
        ).upper()
    assert column["nullable"] is True
    assert str(column["type"]).upper() == expected_type
    assert revision == "20261115_retire_completion"


def test_native_answer_decision_downgrade_refuses_written_metadata(monkeypatch) -> None:
    module = _module()

    class Result:
        def first(self):
            return object()

    class Bind:
        def execute(self, _statement):
            return Result()

    monkeypatch.setattr(module.sa, "inspect", lambda _bind: type("Inspector", (), {
        "get_columns": lambda _self, _table: [{"name": "answer_decision_json"}],
    })())
    monkeypatch.setattr(module.op, "get_bind", lambda: Bind())
    with pytest.raises(RuntimeError, match="decision metadata"):
        module.downgrade()


@pytest.mark.non_rag_mariadb
def test_native_answer_decision_downgrade_refuses_populated_disposable_row(migrated_native_schema) -> None:
    """A real guarded row blocks destructive rollback before the column drops."""
    from hashlib import sha256
    from uuid import uuid4

    from alembic import command
    from alembic.config import Config
    from sqlalchemy.orm import Session

    from scr.DB.crud.jobs import RagChatJobRepository
    from scr.DB.schemas.native_library import NativeAnswerDecision
    from scr.stores.access.backend_client import StudentAccessContext

    job_id = uuid4()
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    question = "synthetic answer-decision downgrade guard"
    decision = NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable",
        valid_citation_count=0, unknown_citation_count=0, source_count=0,
        threshold_status="not_applicable", post_processing_status="not_applicable",
        query_status="not_applicable", fallback_status="none",
        prompt_version="raven-native-answer-v1",
    )
    with Session(migrated_native_schema) as session:
        job = RagChatJobRepository(session).accept_native_answer_in_transaction(
            access=access,
            job_id=job_id,
            site="synthetic-decision-downgrade.test",
            channel_id=f"thread-{job_id.hex}",
            question_message_id=f"source-{job_id.hex}",
            source_revision=1,
            question=question,
            question_digest=sha256(question.encode("utf-8")).hexdigest(),
            raven_reply_message_id=None,
            global_queue_limit=100,
            owner_queue_limit=100,
        )
        job.answer_decision_json = decision.canonical_json
        session.commit()

    with pytest.raises(RuntimeError, match="decision metadata"):
        command.downgrade(Config(str(ROOT / "alembic.ini")), "20261006_library_select")

    with migrated_native_schema.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one() == "20261007_answer_decision"


def test_native_answer_decision_names_the_row_size_recovery_contract() -> None:
    """The revision must recognise 1118 narrowly and nothing else."""
    module = _module()
    assert module._ER_TOO_BIG_ROWSIZE == 1118

    class Orig(Exception):
        def __init__(self, *args):
            self.args = args

    assert module._is_row_size_error(type("E", (Exception,), {"orig": Orig(1118, "Row size too large")})())
    # A different server error must propagate, so the rebuild is never paid for
    # a condition it cannot repair.
    assert not module._is_row_size_error(type("E", (Exception,), {"orig": Orig(1062, "Duplicate entry")})())
    assert not module._is_row_size_error(RuntimeError("row size too large"))


@pytest.mark.non_rag_mariadb
def test_repeated_round_trips_no_longer_exhaust_the_row_size_budget(migrated_native_schema) -> None:
    """Prove the downgrade survives an exhausted instant-DDL budget.

    MariaDB's default ``ALGORITHM=INSTANT`` ``DROP COLUMN`` keeps one metadata
    slot per dropped column, counted against the clustered index's 8126-byte
    row-size budget until the table is physically rebuilt.  Enough
    upgrade/downgrade pairs of this revision therefore make the *next*
    ``DROP COLUMN`` fail with ``1118 ER_TOO_BIG_ROWSIZE``.

    This drives ``rag_chat_jobs`` to exactly that brink and then does an A/B at
    the same brink: a bare instant ``DROP COLUMN`` must still fail -- so the
    brink is real and the defect is a server property, not a test artifact --
    and the revision's own ``downgrade`` must then succeed.  The A half is run
    against a scratch column, never against ``answer_decision_json``, so a
    surprising success cannot damage the schema the rest of the suite shares.

    Everything runs under ``finally``: this test deliberately leaves the table
    in a state where DDL fails, and a mid-way failure must not hand that state,
    or a half-downgraded revision, to the next test in this shared schema.
    """

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    config = Config(str(ROOT / "alembic.ini"))
    engine = migrated_native_schema
    scratch = "row_size_budget_probe"
    module = _module()

    def columns() -> set[str]:
        with engine.connect() as connection:
            return {item["name"] for item in inspect(connection).get_columns("rag_chat_jobs")}

    def add_scratch() -> None:
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE rag_chat_jobs ADD COLUMN {scratch} TEXT NULL"))

    def drop_scratch() -> None:
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE rag_chat_jobs DROP COLUMN {scratch}"))

    def rebuild() -> None:
        """A null rebuild: no column, index, constraint or row changes."""
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE rag_chat_jobs FORCE"))

    def reclaim() -> None:
        """Restore a physically clean table with no scratch column."""
        rebuild()
        if scratch in columns():
            drop_scratch()
            rebuild()

    try:
        # Isolate this revision before exhausting the instant-DDL budget;
        # newer migrations also drop job columns when traversing from head.
        command.downgrade(config, "20261007_answer_decision")
        # 1. Start from a physically clean table, so the budget measured below
        #    is this table's own and not whatever earlier tests in this shared
        #    disposable schema already consumed.  Without it the count
        #    underestimates a rebuilt table's budget and step 3 stops short of
        #    the brink.
        reclaim()

        # 2. Discover the budget by consuming it.  Bounded, so a server that
        #    does not accumulate reports that instead of hanging the suite.
        limit = 2000
        exhausted_at = None
        for attempt in range(1, limit + 1):
            add_scratch()
            try:
                drop_scratch()
            except OperationalError as error:
                assert module._is_row_size_error(error), str(error)
                exhausted_at = attempt
                break
        assert exhausted_at is not None, (
            f"{limit} instant add/drop cycles did not exhaust the row-size budget; "
            "this server does not reproduce the accumulation this revision guards against"
        )
        assert exhausted_at > 1, "the table was already at the brink before this test began"

        # 3. Back to a clean table, then one cycle short of failure: the brink,
        #    with no scratch column present.
        reclaim()
        for _ in range(exhausted_at - 1):
            add_scratch()
            drop_scratch()
        assert scratch not in columns()
        assert "answer_decision_json" in columns()

        # 4a. A bare instant drop at this brink still fails.  Run on the
        #     scratch column: ``1118`` leaves the table unchanged, so the brink
        #     survives for 4b, and the real column is never at risk.
        add_scratch()
        with pytest.raises(OperationalError) as raised:
            drop_scratch()
        assert module._is_row_size_error(raised.value), str(raised.value)
        assert "answer_decision_json" in columns()

        # 4b. The revision's downgrade completes at that same brink, because it
        #     reclaims the slots itself instead of aborting the migration.
        command.downgrade(config, "20261006_library_select")
        assert "answer_decision_json" not in columns()

        # 5. The recovery really did rebuild: the slots are back, so the
        #     scratch column the brink left behind now drops at normal cost and
        #     a further full round trip costs nothing.
        drop_scratch()
        command.upgrade(config, "head")
        assert "answer_decision_json" in columns()
        command.downgrade(config, "20261006_library_select")
        command.upgrade(config, "head")
        assert "answer_decision_json" in columns()
    finally:
        try:
            rebuild()
            if scratch in columns():
                drop_scratch()
            if "answer_decision_json" not in columns():
                command.downgrade(config, "20261006_library_select")
            command.upgrade(config, "head")
            rebuild()
        except Exception:  # noqa: BLE001 - never mask the real assertion
            pass

    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT version_num FROM rag_alembic_version")
        ).scalar_one() == "20261115_retire_completion"
    assert scratch not in columns()
    assert "answer_decision_json" in columns()
