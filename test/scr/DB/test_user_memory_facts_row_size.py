"""Row-size headroom on ``user_memory_facts``, measured rather than estimated.

Why this file exists
--------------------
An agent hit ``1118 Row size too large ... maximum 8126`` on
``ALTER TABLE user_memory_facts ADD COLUMN ...``.  It repaired the immediate
cause -- a half-applied disposable schema -- and flagged a durable one: that
``user_memory_facts`` "sits within a few bytes of InnoDB's 8126-byte row
limit, with six ``VARCHAR(255) utf8mb4`` columns consuming most of the
budget", so "the next column added to that table will fail the same way".

That flag is reproducible and it is wrong, and both halves matter.

**It is reproducible.** Summing each column's declared maximum width from
``information_schema.COLUMNS`` -- ``character_octet_length`` plus its length
bytes, with ``TEXT`` counted as a 20-byte off-page pointer -- gives **8103 of
8126** on the migrated head, i.e. 23 bytes of apparent headroom, and the six
``VARCHAR(255) utf8mb4`` columns are 6 x 1022 = 6132 of that, 76%.  Anyone who
estimates the budget this way will reach the same alarming number.
``test_the_declared_width_sum_is_not_the_row_size_budget`` pins it, so the
alarm cannot be re-raised as a new discovery.

**It is wrong**, because that model is not how InnoDB accounts for the 8126
limit in ``ROW_FORMAT=DYNAMIC``.  A variable-length column there is eligible
to be stored off-page for roughly a 20-byte reference plus a local prefix, so
a ``VARCHAR(255) utf8mb4`` costs about 132 bytes against the budget, not its
1022-byte declared maximum.  Measured on the pinned server (MariaDB 11.8.9)
against the migrated head: ``user_memory_facts`` still accepts **56** more
``VARCHAR(255) utf8mb4`` columns, or 347 more ``TEXT`` columns, before
``1118``; in fixed-width probe bytes it has **7395** free of the **8160** a
minimal ``ROW_FORMAT=DYNAMIC`` table in this schema offers, so it consumes
about **765 bytes, 9.4%**.  Narrowing all six to ``VARCHAR(32)`` moves 56 to
61 -- the width is almost irrelevant, exactly as the per-dropped-column slot
story in ``20261008``'s docstring is.

What the real hazard is
-----------------------
The budget is finite, shared by the whole table, and **consumed by every
column the table has ever instantly dropped**: MariaDB's default
``ALGORITHM=INSTANT`` ``DROP COLUMN`` keeps one metadata slot per dropped
column until the table is physically rebuilt.  That is the condition the
recovery in ``scr/DB/alembic_ownership.py`` handles for four revisions, and it
is what the live failure actually was.  When this table was first measured it
was carrying 510 probe-bytes of such slot debt (6885 free instead of 7395),
and 29 add/drop cycles put it at a brink where even ``DROP COLUMN`` raised
``1118`` -- at which point ``ALTER TABLE ... FORCE`` alone no longer helps and
the drop has to be issued with ``ALGORITHM=COPY``.

So the guard below measures the real budget and fails while there is still
room to act, rather than at the migration that aborts.

What the next column addition requires
--------------------------------------
Measured, in the order to try them:

1. **Nothing.** One more ``VARCHAR(255) utf8mb4`` column fits today, with 55
   to spare.  If a migration on this table reports ``1118`` the first move is
   ``ALTER TABLE user_memory_facts FORCE`` -- it is almost certainly
   accumulated instant-drop slots, not the declared schema.
2. **Move a non-indexed column off-page**, the precedent ``20261009`` and
   ``20261010`` set for ``retrieval_results.document_id``: converting any of
   ``raven_source_message_id``, ``display_title``,
   ``summary_watermark_message_id`` or ``rag_library_course_ref`` to ``TEXT``
   is accepted and buys one more ``VARCHAR(255)`` column each (56 -> 57).
   ``raven_site`` and ``raven_channel_id`` **cannot** be converted: they sit
   in ``ix_user_memory_facts_raven_owner_channel`` and the conversion is
   refused with ``1071 Specified key was too long``.  That is why
   ``20261009``'s own comment says "non-indexed document ID".
3. **Not a row-format change.** ``ROW_FORMAT=COMPACT`` is refused outright
   with ``1709 Index column size too large; the maximum column size is 767
   bytes``, and ``COMPRESSED`` measures *worse* (7140 probe-bytes against
   7395).  ``DYNAMIC`` is not a default this table happens to have; it is the
   only format it can be in, and it is the whole reason the headroom exists.
4. **Not narrowing.** All six narrowed to ``VARCHAR(32)`` buys five columns.

How the measurement avoids consuming what it measures
-----------------------------------------------------
Every probe runs against ``CREATE TABLE ... LIKE user_memory_facts``, whose
column DDL is identical (asserted below) and which is dropped afterwards.  The
real table is never altered, so this guard costs it no row-size budget however
often it runs -- which matters, because measuring by ``ADD``/``DROP`` on the
table itself is what left an earlier disposable schema at the brink.
"""
from __future__ import annotations

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import OperationalError


# The server's own stated maximum, from the ``1118`` message text on a 16K page.
INNODB_MAX_ROW_SIZE = 8126

# ``VARCHAR(255) CHARACTER SET utf8mb4`` is the shape this table keeps growing
# by, so it is the unit the threshold is stated in.
VARCHAR_255_UTF8MB4 = "VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"

# The floor.  Measured headroom is 56 such columns; this fails at 12, leaving
# four revisions' worth of room to react.  A failure here is not a migration
# that aborted -- it is a warning that the next few will.
MINIMUM_HEADROOM_IN_VARCHAR_255_COLUMNS = 12

# Bounded so a server that does not reproduce the limit reports that instead
# of hanging the suite.
_PROBE_CEILING = 120

PROBE_TABLE = "row_size_headroom_probe_user_memory_facts"
TABLE = "user_memory_facts"

# The six columns the original report named.
SIX_WIDE_IDENTIFIER_COLUMNS = (
    "display_title",
    "rag_library_course_ref",
    "raven_channel_id",
    "raven_site",
    "raven_source_message_id",
    "summary_watermark_message_id",
)


def _execute(engine, statement: str) -> None:
    with engine.begin() as connection:
        connection.execute(text(statement))


def _is_row_size_error(error: BaseException) -> bool:
    """``1118`` only, the same narrow test the four revisions share."""

    from scr.DB.alembic_ownership import is_row_size_error

    return is_row_size_error(error)


def _create_probe(engine, *, setup: tuple[str, ...] = ()) -> None:
    _execute(engine, f"DROP TABLE IF EXISTS {PROBE_TABLE}")
    _execute(engine, f"CREATE TABLE {PROBE_TABLE} LIKE {TABLE}")
    for statement in setup:
        _execute(engine, statement.format(probe=PROBE_TABLE))


def _columns_accepted(engine, spec: str, *, ceiling: int = _PROBE_CEILING) -> int:
    """How many more columns of ``spec`` the probe copy accepts before ``1118``.

    Measured by consuming it, because no cheap precondition exists: the
    accumulated-slot and off-page accounting InnoDB applies is not published in
    ``INNODB_SYS_TABLES``, ``INNODB_SYS_COLUMNS`` or ``INNODB_SYS_FIELDS``.
    """

    accepted = 0
    while accepted < ceiling:
        try:
            _execute(
                engine,
                f"ALTER TABLE {PROBE_TABLE} ADD COLUMN probe_{accepted} {spec} NULL",
            )
        except OperationalError as error:
            if not _is_row_size_error(error):
                raise
            break
        accepted += 1
    return accepted


def _declared_width_sum(engine) -> tuple[int, dict[str, int]]:
    """The naive ``information_schema`` model, which this file exists to refute."""

    fixed = {
        "uuid": 16, "int": 4, "bigint": 8, "smallint": 2, "tinyint": 1,
        "datetime": 8, "date": 3, "time": 4, "timestamp": 4,
        "float": 4, "double": 8,
    }
    off_page = {
        "text", "tinytext", "mediumtext", "longtext",
        "blob", "tinyblob", "mediumblob", "longblob",
    }
    with engine.connect() as connection:
        schema = connection.execute(text("SELECT DATABASE()")).scalar_one()
        rows = connection.execute(
            text(
                "SELECT column_name, data_type, character_octet_length "
                "FROM information_schema.COLUMNS "
                "WHERE table_schema = :schema AND table_name = :table "
                "ORDER BY ordinal_position"
            ),
            {"schema": schema, "table": TABLE},
        ).all()
    assert rows, "user_memory_facts is not present in the migrated schema"
    per_column: dict[str, int] = {}
    for name, data_type, octets in rows:
        if data_type in off_page:
            cost = 20 + 2
        elif data_type in {"varchar", "varbinary", "char", "binary"}:
            width = int(octets)
            cost = width + (2 if width > 255 else 1)
        else:
            cost = fixed.get(data_type, 8)
        per_column[str(name)] = cost
    return sum(per_column.values()), per_column


@pytest.fixture
def row_size_probe(migrated_native_schema):
    """A throwaway copy of ``user_memory_facts``; the original is never altered."""

    engine = migrated_native_schema
    before = {item["name"] for item in inspect(engine).get_columns(TABLE)}
    try:
        yield engine
    finally:
        _execute(engine, f"DROP TABLE IF EXISTS {PROBE_TABLE}")
    after = {item["name"] for item in inspect(engine).get_columns(TABLE)}
    assert after == before, "the probe must never touch user_memory_facts itself"


@pytest.mark.non_rag_mariadb
def test_the_probe_copy_has_the_same_column_ddl_as_the_real_table(row_size_probe) -> None:
    """Otherwise the measurement below is of something else.

    ``CREATE TABLE ... LIKE`` is what makes this guard free to run: it
    reproduces the definitions the ``8126`` check reads, including the row
    format, without consuming the real table's budget.
    """

    engine = row_size_probe
    _create_probe(engine)
    with engine.connect() as connection:
        real = connection.execute(text(f"SHOW CREATE TABLE {TABLE}")).first()[1]
        probe = connection.execute(text(f"SHOW CREATE TABLE {PROBE_TABLE}")).first()[1]
    # Everything after the table name: columns, keys, engine, row format.
    assert real.split("(", 1)[1] == probe.split("(", 1)[1]


@pytest.mark.non_rag_mariadb
def test_user_memory_facts_keeps_row_size_headroom_for_the_next_column(
    row_size_probe,
) -> None:
    """THE GUARD.  Fails while there is still room to act, reporting the figure.

    The failure mode this replaces is a migration that aborts in production,
    which no review catches and no comment prevents.
    """

    engine = row_size_probe
    _create_probe(engine)
    accepted = _columns_accepted(engine, VARCHAR_255_UTF8MB4)

    _create_probe(engine)
    probe_bytes = 255 * _columns_accepted(engine, "BINARY(255)", ceiling=80)

    naive_sum, _per_column = _declared_width_sum(engine)

    assert accepted < _PROBE_CEILING, (
        f"{_PROBE_CEILING} added columns did not reach 1118; this server does not "
        "reproduce the row-size limit this guard measures"
    )
    assert accepted >= MINIMUM_HEADROOM_IN_VARCHAR_255_COLUMNS, (
        f"user_memory_facts row-size headroom has fallen to {accepted} more "
        f"{VARCHAR_255_UTF8MB4} columns (floor is "
        f"{MINIMUM_HEADROOM_IN_VARCHAR_255_COLUMNS}; it measured 56 when this "
        f"guard was written). Equivalently {probe_bytes} fixed-width probe bytes "
        f"free of the {INNODB_MAX_ROW_SIZE}-byte clustered-index budget, so about "
        f"{INNODB_MAX_ROW_SIZE - probe_bytes} bytes are consumed. The next "
        "ADD COLUMN on this table is close to failing with 1118. First try "
        "ALTER TABLE user_memory_facts FORCE -- accumulated instant-drop "
        "metadata slots are the usual cause and a rebuild reclaims all of them. "
        "If the declared schema really is the cause, move a NON-INDEXED wide "
        "column off-page to TEXT as 20261009/20261010 did for "
        "retrieval_results.document_id; raven_site and raven_channel_id cannot "
        "move, they are indexed. Do not switch row format: COMPACT is refused "
        "with 1709 and COMPRESSED measures worse. See this module's docstring."
    )


@pytest.mark.non_rag_mariadb
def test_the_headroom_measurement_actually_moves_when_the_table_is_crowded(
    row_size_probe,
) -> None:
    """Mutation-check the guard: a crowded table must measure less headroom.

    A guard whose number never changes is a guard that cannot fail for the
    reason it claims.  Crowding the probe copy with wide columns must reduce
    the count, and crowding it past the floor must take it below the
    threshold -- proved here on a throwaway copy, so the real table's budget
    is never spent to demonstrate it.
    """

    engine = row_size_probe
    _create_probe(engine)
    baseline = _columns_accepted(engine, VARCHAR_255_UTF8MB4)

    crowding = tuple(
        f"ALTER TABLE {{probe}} ADD COLUMN crowd_{index} {VARCHAR_255_UTF8MB4} NULL"
        for index in range(baseline - MINIMUM_HEADROOM_IN_VARCHAR_255_COLUMNS + 1)
    )
    _create_probe(engine, setup=crowding)
    crowded = _columns_accepted(engine, VARCHAR_255_UTF8MB4)

    assert crowded < baseline
    assert crowded < MINIMUM_HEADROOM_IN_VARCHAR_255_COLUMNS, (
        f"crowding the copy with {len(crowding)} wide columns left {crowded} "
        f"headroom, still at or above the {MINIMUM_HEADROOM_IN_VARCHAR_255_COLUMNS} "
        "floor, so the guard would not have fired"
    )


@pytest.mark.non_rag_mariadb
def test_the_declared_width_sum_is_not_the_row_size_budget(row_size_probe) -> None:
    """Pin the false alarm and its refutation side by side.

    If this ever fails because the naive sum dropped below the limit, the
    estimate and the measurement have converged and the note in this module's
    docstring needs rewriting -- which is exactly when someone should look.
    """

    engine = row_size_probe
    naive_sum, per_column = _declared_width_sum(engine)

    # The alarm is reproducible: the naive model says the table is full.
    assert naive_sum > INNODB_MAX_ROW_SIZE - 200, (
        f"the declared-width sum is {naive_sum}, no longer near "
        f"{INNODB_MAX_ROW_SIZE}; this module's docstring explains a false alarm "
        "that can no longer be reproduced and must be revisited"
    )
    # And the six wide identifier columns really are most of it.
    six = sum(per_column[name] for name in SIX_WIDE_IDENTIFIER_COLUMNS)
    assert six > naive_sum // 2

    # The measurement disagrees, by a wide margin, and the measurement is what
    # the server enforces.
    _create_probe(engine)
    accepted = _columns_accepted(engine, VARCHAR_255_UTF8MB4)
    assert accepted > 20, (
        f"only {accepted} more {VARCHAR_255_UTF8MB4} columns fit; the declared-"
        "width estimate and the measured budget have converged"
    )


@pytest.mark.non_rag_mariadb
def test_dynamic_row_format_is_the_reason_the_headroom_exists(row_size_probe) -> None:
    """``DYNAMIC`` is not incidental here, and ``COMPACT`` is not available.

    Off-page storage of the wide variable-length columns is the entire gap
    between the 23-byte estimate and the measured budget.  A future revision
    that sets a different row format on this table would close that gap, so
    the format is asserted rather than assumed.
    """

    engine = row_size_probe
    with engine.connect() as connection:
        schema = connection.execute(text("SELECT DATABASE()")).scalar_one()
        row_format = connection.execute(
            text(
                "SELECT row_format FROM information_schema.TABLES "
                "WHERE table_schema = :schema AND table_name = :table"
            ),
            {"schema": schema, "table": TABLE},
        ).scalar_one()
    assert row_format.upper() == "DYNAMIC", row_format

    _create_probe(engine)
    with pytest.raises(OperationalError) as raised:
        _execute(engine, f"ALTER TABLE {PROBE_TABLE} ROW_FORMAT=COMPACT")
    # 1709: an index column already exceeds COMPACT's 767-byte key limit.
    assert "1709" in str(raised.value) or "767" in str(raised.value)


@pytest.mark.non_rag_mariadb
def test_only_the_non_indexed_wide_columns_can_move_off_page(row_size_probe) -> None:
    """The documented escape route, and the two columns it does not cover.

    ``20261009``/``20261010`` moved ``retrieval_results.document_id`` off-page
    and that is the precedent to follow -- but it worked because the column was
    not indexed.  This records which of the six here are, so the next person
    does not discover ``1071`` by attempting it in a migration.
    """

    engine = row_size_probe
    with engine.connect() as connection:
        schema = connection.execute(text("SELECT DATABASE()")).scalar_one()
        indexed = {
            str(name)
            for (name,) in connection.execute(
                text(
                    "SELECT DISTINCT column_name FROM information_schema.STATISTICS "
                    "WHERE table_schema = :schema AND table_name = :table"
                ),
                {"schema": schema, "table": TABLE},
            )
        }

    assert {"raven_site", "raven_channel_id"} <= indexed
    movable = [name for name in SIX_WIDE_IDENTIFIER_COLUMNS if name not in indexed]
    assert set(movable) == {
        "display_title",
        "rag_library_course_ref",
        "raven_source_message_id",
        "summary_watermark_message_id",
    }

    for name in movable:
        _create_probe(engine)
        _execute(engine, f"ALTER TABLE {PROBE_TABLE} MODIFY COLUMN {name} TEXT NULL")

    for name in ("raven_site", "raven_channel_id"):
        _create_probe(engine)
        with pytest.raises(OperationalError) as raised:
            _execute(engine, f"ALTER TABLE {PROBE_TABLE} MODIFY COLUMN {name} TEXT NULL")
        assert "1071" in str(raised.value) or "too long" in str(raised.value).lower()
