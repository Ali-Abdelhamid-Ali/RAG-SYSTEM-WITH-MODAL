"""Migration contract for nullable hybrid retrieval provenance."""
from __future__ import annotations

from scr.schema_revision import CURRENT_SCHEMA_REVISION

import importlib.util
from pathlib import Path

import pytest
from sqlalchemy import inspect, text


ROOT = Path(__file__).resolve().parents[3]


def _module():
    spec = importlib.util.spec_from_file_location(
        "hybrid_retrieval_provenance_migration",
        ROOT / "alembic/versions/20261009_hybrid_retrieval_provenance.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_hybrid_retrieval_provenance_migration_is_project_scoped_and_additive() -> None:
    module = _module()
    assert (module.revision, module.down_revision) == (
        "20261009_hybrid_provenance", "20261008_library_index_profile",
    )
    assert tuple(name for name, _datatype in module._COLUMNS) == (
        "sparse_score", "fused_rank_score", "score_basis", "collection_policy_version",
    )


@pytest.mark.non_rag_mariadb
def test_hybrid_retrieval_provenance_columns_are_nullable_at_current_head(migrated_native_schema) -> None:
    with migrated_native_schema.connect() as connection:
        columns = {item["name"]: item for item in inspect(connection).get_columns("retrieval_results")}
        revision = connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one()
    assert all(columns[name]["nullable"] is True for name in (
        "sparse_score", "fused_rank_score", "score_basis", "collection_policy_version",
    ))
    assert str(columns["sparse_score"]["type"]).upper().startswith("FLOAT")
    assert str(columns["fused_rank_score"]["type"]).upper().startswith("FLOAT")
    assert str(columns["score_basis"]["type"]).upper().startswith("VARCHAR(32)")
    assert str(columns["collection_policy_version"]["type"]).upper().startswith("VARCHAR(32)")
    # The legacy nullable document identifier must be off-page before the
    # hybrid additions; MariaDB otherwise rejects the FLOAT add at its inline
    # row-size boundary.
    assert str(columns["document_id"]["type"]).upper().startswith("TEXT")
    assert revision == CURRENT_SCHEMA_REVISION


def test_hybrid_retrieval_provenance_downgrade_refuses_recorded_values(monkeypatch) -> None:
    module = _module()

    class Result:
        def first(self):
            return object()

    class Bind:
        def execute(self, _statement):
            return Result()

    monkeypatch.setattr(module.sa, "inspect", lambda _bind: type("Inspector", (), {
        "get_columns": lambda _self, _table: [{"name": name} for name, _datatype in module._COLUMNS],
    })())
    monkeypatch.setattr(module.op, "get_bind", lambda: Bind())
    with pytest.raises(RuntimeError, match="hybrid retrieval provenance"):
        module.downgrade()


@pytest.mark.non_rag_mariadb
def test_hybrid_retrieval_provenance_downgrade_refuses_recorded_value_in_disposable_schema(migrated_native_schema) -> None:
    """A live guarded rollback preserves recorded hybrid score provenance."""
    from uuid import uuid4

    from alembic import command
    from alembic.config import Config
    from sqlalchemy.orm import Session

    from scr.DB.models.retrieval_result import RetrievalResult

    provenance_key = uuid4().hex * 2
    with Session(migrated_native_schema) as session:
        session.add(RetrievalResult(
            id=uuid4(),
            raven_owner_user_id="synthetic.student@example.invalid",
            raven_site="synthetic.test",
            raven_channel_id=f"thread-{uuid4().hex}",
            raven_query_message_id=f"source-{uuid4().hex}",
            raven_provenance_key=provenance_key,
            retrieval_request_id=uuid4(),
            provider="synthetic-provider",
            collection_name="student_materials_hybrid_v1",
            chunk_id=str(uuid4()),
            selected_rank=1,
            vector_score=None,
            sparse_score=1.0,
            fused_rank_score=0.5,
            score_basis="rrf-v1",
            collection_policy_version="hybrid-v1",
        ))
        session.commit()

    with pytest.raises(RuntimeError, match="hybrid retrieval provenance"):
        command.downgrade(Config(str(ROOT / "alembic.ini")), "20261008_library_index_profile")

    with migrated_native_schema.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one() == "20261009_hybrid_provenance"


def test_hybrid_retrieval_provenance_names_the_row_size_recovery_contract() -> None:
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
def test_hybrid_retrieval_provenance_repeated_round_trips_no_longer_exhaust_the_row_size_budget(
    migrated_native_schema,
) -> None:
    """Prove this downgrade survives an exhausted instant-DDL budget.

    MariaDB's default ``ALGORITHM=INSTANT`` ``DROP COLUMN`` keeps one metadata
    slot per dropped column, counted against the clustered index's 8126-byte
    row-size budget until the table is physically rebuilt.  Enough
    upgrade/downgrade pairs of this revision therefore make the *next*
    ``DROP COLUMN`` fail with ``1118 ER_TOO_BIG_ROWSIZE``.

    The schema is first moved to sit exactly **on** this revision, so the
    single step exercised below is this revision's own ``downgrade`` and not a
    neighbour's.  ``retrieval_results`` is then driven to the brink and an A/B is
    run at that one brink: a bare instant ``DROP COLUMN`` must still fail --
    so the brink is real and the defect is a server property, not a test
    artifact -- and this revision's ``downgrade`` must then succeed.  The A
    half runs against a scratch column, never against the four provenance columns, so a
    surprising success cannot damage the schema the rest of the suite shares.

    Everything runs under ``finally``: this test deliberately leaves the table
    in a state where DDL fails, and a mid-way failure must not hand that
    state, or a half-downgraded revision, to the next test in this shared
    schema.
    """

    from alembic import command
    from alembic.config import Config
    from sqlalchemy.exc import OperationalError

    config = Config(str(ROOT / "alembic.ini"))
    engine = migrated_native_schema
    table = "retrieval_results"
    scratch = "row_size_budget_probe"
    module = _module()

    def columns() -> set[str]:
        with engine.connect() as connection:
            return {item["name"] for item in inspect(connection).get_columns(table)}

    def add_scratch() -> None:
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {scratch} TEXT NULL"))

    def drop_scratch() -> None:
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE {table} DROP COLUMN {scratch}"))

    def rebuild() -> None:
        """A null rebuild: no column, index, constraint or row changes."""
        with engine.begin() as connection:
            connection.execute(text(f"ALTER TABLE {table} FORCE"))

    def reclaim() -> None:
        """Restore a physically clean table with no scratch column."""
        rebuild()
        if scratch in columns():
            drop_scratch()
            rebuild()

    try:
        # 1. Sit exactly on this revision, so step 4b downgrades this revision
        #    and nothing else, and so the budget measured in step 2 is the one
        #    its own ``downgrade`` will actually face.
        command.downgrade(config, "20261009_hybrid_provenance")

        # 2. Start from a physically clean table, so the budget measured below
        #    is this table's own and not whatever earlier tests in this shared
        #    disposable schema already consumed.  Measuring from a partly
        #    consumed table underestimates a rebuilt table's budget and step 3
        #    would then stop short of the brink.
        reclaim()

        # 3. Discover the budget by consuming it.  Bounded, so a server that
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

        # 4. Back to a clean table, then one cycle short of failure: the brink,
        #    with no scratch column present.
        reclaim()
        for _ in range(exhausted_at - 1):
            add_scratch()
            drop_scratch()
        assert scratch not in columns()
        assert {name for name, _datatype in module._COLUMNS} <= columns()

        # 5a. A bare instant drop at this brink still fails.  Run on the
        #     scratch column: ``1118`` leaves the table unchanged, so the brink
        #     survives for 5b, and the revision's real columns are never at
        #     risk.
        add_scratch()
        with pytest.raises(OperationalError) as raised:
            drop_scratch()
        assert module._is_row_size_error(raised.value), str(raised.value)
        assert {name for name, _datatype in module._COLUMNS} <= columns()

        # 5b. This revision's downgrade completes at that same brink, because
        #     it reclaims the slots itself instead of aborting the migration.
        command.downgrade(config, "20261008_library_index_profile")
        assert not ({name for name, _datatype in module._COLUMNS} & columns())

        # 6. The recovery really did rebuild: the slots are back, so the
        #     scratch column the brink left behind now drops at normal cost and
        #     a further full round trip costs nothing.
        drop_scratch()
        command.upgrade(config, "20261009_hybrid_provenance")
        assert {name for name, _datatype in module._COLUMNS} <= columns()
        command.downgrade(config, "20261008_library_index_profile")
        command.upgrade(config, "20261009_hybrid_provenance")
        assert {name for name, _datatype in module._COLUMNS} <= columns()
    finally:
        try:
            rebuild()
            if scratch in columns():
                drop_scratch()
            command.upgrade(config, "head")
            rebuild()
        except Exception:  # noqa: BLE001 - never mask the real assertion
            pass

    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT version_num FROM rag_alembic_version")
        ).scalar_one() == CURRENT_SCHEMA_REVISION
    assert scratch not in columns()
    assert {name for name, _datatype in module._COLUMNS} <= columns()
