"""Forward convergence contract for the off-page retrieval document ID."""
from __future__ import annotations

from scr.schema_revision import CURRENT_SCHEMA_REVISION

import importlib.util
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import inspect, text


ROOT = Path(__file__).resolve().parents[3]


def _module():
    spec = importlib.util.spec_from_file_location(
        "retrieval_document_text_migration",
        ROOT / "alembic/versions/20261010_retrieval_document_text.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_retrieval_document_text_migration_has_contiguous_owned_revision() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == (
        "20261010_retrieval_doc_text", "20261009_hybrid_provenance",
    )


@pytest.mark.non_rag_mariadb
def test_retrieval_document_text_converges_recorded_009_schema_without_losing_legacy_value(
    migrated_native_schema,
) -> None:
    """Recorded 009 installations need this forward migration; 009 is not rerun."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.orm import Session

    from scr.DB.models.retrieval_result import RetrievalResult

    document_id = "legacy-document-" + uuid4().hex
    with Session(migrated_native_schema) as session:
        row = RetrievalResult(
            id=uuid4(),
            raven_owner_user_id="synthetic.student@example.invalid",
            raven_site="synthetic.test",
            raven_channel_id=f"thread-{uuid4().hex}",
            raven_query_message_id=f"source-{uuid4().hex}",
            raven_provenance_key=uuid4().hex * 2,
            retrieval_request_id=uuid4(),
            provider="synthetic-provider",
            collection_name="student_materials_hybrid_v1",
            document_id=document_id,
            chunk_id=str(uuid4()),
            selected_rank=1,
        )
        session.add(row)
        session.commit()
        row_id = row.id

    config = Config(str(ROOT / "alembic.ini"))
    # This runs the new revision's guarded downgrade, accurately reproducing
    # an already-recorded 009 schema with VARCHAR document_id.
    command.downgrade(config, "20261009_hybrid_provenance")
    with migrated_native_schema.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one() == "20261009_hybrid_provenance"
        columns = {item["name"]: item for item in inspect(connection).get_columns("retrieval_results")}
        assert str(columns["document_id"]["type"]).upper().startswith("VARCHAR(255)")
        assert connection.execute(text("SELECT document_id FROM retrieval_results WHERE id = :id"), {"id": str(row_id)}).scalar_one() == document_id
        # The external fixture contract is never part of this project migration.
        assert inspect(connection).has_table("rag_nonrag_test_sentinel")

    command.upgrade(config, "head")
    with migrated_native_schema.connect() as connection:
        columns = {item["name"]: item for item in inspect(connection).get_columns("retrieval_results")}
        assert connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one() == CURRENT_SCHEMA_REVISION
        assert str(columns["document_id"]["type"]).upper().startswith("TEXT")
        assert connection.execute(text("SELECT document_id FROM retrieval_results WHERE id = :id"), {"id": str(row_id)}).scalar_one() == document_id
        assert inspect(connection).has_table("rag_nonrag_test_sentinel")


@pytest.mark.non_rag_mariadb
def test_retrieval_document_text_downgrade_refuses_long_existing_value(migrated_native_schema) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.orm import Session

    from scr.DB.models.retrieval_result import RetrievalResult

    with Session(migrated_native_schema) as session:
        session.add(RetrievalResult(
            id=uuid4(),
            raven_owner_user_id="synthetic.student@example.invalid",
            raven_site="synthetic.test",
            raven_channel_id=f"thread-{uuid4().hex}",
            raven_query_message_id=f"source-{uuid4().hex}",
            raven_provenance_key=uuid4().hex * 2,
            retrieval_request_id=uuid4(),
            provider="synthetic-provider",
            collection_name="student_materials_hybrid_v1",
            document_id="x" * 256,
            chunk_id=str(uuid4()),
            selected_rank=1,
        ))
        session.commit()

    with pytest.raises(RuntimeError, match="document IDs exceed legacy bound"):
        command.downgrade(Config(str(ROOT / "alembic.ini")), "20261009_hybrid_provenance")


def test_retrieval_document_text_downgrade_performs_no_instant_drop_column() -> None:
    """This revision must stay a pure retype, which is why it needs no recovery.

    Its neighbours ``20261008``, ``20261009`` and ``20261011`` carry a
    ``1118 ER_TOO_BIG_ROWSIZE`` recovery because their downgrades issue instant
    ``DROP COLUMN``.  This one does not, and must not acquire one without also
    acquiring that recovery.
    """
    source = (ROOT / "alembic/versions/20261010_retrieval_document_text.py").read_text(encoding="utf-8")
    assert "drop_column" not in source


@pytest.mark.non_rag_mariadb
def test_retrieval_document_text_downgrade_survives_an_exhausted_row_size_budget(
    migrated_native_schema,
) -> None:
    """A measured negative: the retype reclaims the slots it would have needed.

    ``retrieval_results`` accumulates one InnoDB metadata slot per instantly
    dropped column against the clustered index's 8126-byte row-size budget.
    At the brink a bare ``DROP COLUMN`` fails with ``1118``.  This revision's
    downgrade narrows ``document_id`` from ``TEXT`` back to ``VARCHAR(255)``,
    which is an ``ALGORITHM=COPY`` rebuild and therefore reclaims every
    accumulated slot as part of the operation it was already performing.  So
    it needs no conditional rebuild, and this test is what establishes that
    rather than assuming it: if the retype ever did start failing at the
    brink, this test fails and the revision needs the neighbours' recovery.

    The brink is built and probed with a scratch column only, so ``document_id``
    is never at risk, and everything is unwound under ``finally``.
    """
    from alembic import command
    from alembic.config import Config
    from sqlalchemy.exc import OperationalError

    config = Config(str(ROOT / "alembic.ini"))
    engine = migrated_native_schema
    table = "retrieval_results"
    scratch = "row_size_budget_probe"

    def execute(statement: str) -> None:
        with engine.begin() as connection:
            connection.execute(text(statement))

    def columns() -> set[str]:
        with engine.connect() as connection:
            return {item["name"] for item in inspect(connection).get_columns(table)}

    def document_id_type() -> str:
        with engine.connect() as connection:
            return str(
                {item["name"]: item for item in inspect(connection).get_columns(table)}["document_id"]["type"]
            ).upper()

    def reclaim() -> None:
        execute(f"ALTER TABLE {table} FORCE")
        if scratch in columns():
            execute(f"ALTER TABLE {table} DROP COLUMN {scratch}")
            execute(f"ALTER TABLE {table} FORCE")

    def is_row_size_error(error: Exception) -> bool:
        arguments = getattr(getattr(error, "orig", None), "args", ()) or ()
        return bool(arguments) and arguments[0] == 1118

    try:
        # Sit exactly on this revision, so the single step below is its own.
        command.downgrade(config, "20261010_retrieval_doc_text")
        assert "TEXT" in document_id_type()

        # Discover the budget from a rebuilt baseline: measuring from a partly
        # consumed table underestimates it and would stop short of the brink.
        reclaim()
        exhausted_at = None
        for attempt in range(1, 2001):
            execute(f"ALTER TABLE {table} ADD COLUMN {scratch} TEXT NULL")
            try:
                execute(f"ALTER TABLE {table} DROP COLUMN {scratch}")
            except OperationalError as error:
                assert is_row_size_error(error), str(error)
                exhausted_at = attempt
                break
        assert exhausted_at is not None, "this server does not accumulate dropped-column slots"
        assert exhausted_at > 1, "the table was already at the brink before this test began"

        # Rebuild, then stop one cycle short: the brink.
        reclaim()
        for _ in range(exhausted_at - 1):
            execute(f"ALTER TABLE {table} ADD COLUMN {scratch} TEXT NULL")
            execute(f"ALTER TABLE {table} DROP COLUMN {scratch}")

        # A: a bare instant drop at this brink fails, on the scratch column
        #    only -- so the brink is a server property, not a test artifact.
        execute(f"ALTER TABLE {table} ADD COLUMN {scratch} TEXT NULL")
        with pytest.raises(OperationalError) as raised:
            execute(f"ALTER TABLE {table} DROP COLUMN {scratch}")
        assert is_row_size_error(raised.value), str(raised.value)

        # B: this revision's downgrade succeeds at that same brink, unaided.
        command.downgrade(config, "20261009_hybrid_provenance")
        assert "TEXT" not in document_id_type()
    finally:
        try:
            execute(f"ALTER TABLE {table} FORCE")
            if scratch in columns():
                execute(f"ALTER TABLE {table} DROP COLUMN {scratch}")
            command.upgrade(config, "head")
            execute(f"ALTER TABLE {table} FORCE")
        except Exception:  # noqa: BLE001 - never mask the real assertion
            pass

    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT version_num FROM rag_alembic_version")
        ).scalar_one() == CURRENT_SCHEMA_REVISION
    assert scratch not in columns()
    assert "TEXT" in document_id_type()
