"""Record which retrieved library candidates the delivered answer cited.

Why the column exists
---------------------
Every library candidate sent to the model is recorded in
``retrieval_results`` for audit, labelled ``S<selected_rank>`` exactly as the
prompt labelled it.  Until this revision the citation read path returned every
recorded candidate, so a free-text answer that cited ``[S1]`` only -- or no
source at all -- still showed the student every candidate that was retrieved.
``cited`` marks the candidates whose label the delivered answer actually
cited; the display read path filters on it, and uncited candidates stay
recorded for audit.

Why ``NOT NULL`` with a server default of ``0``
-----------------------------------------------
``cited`` is a fact about one answer and one candidate, and it is either true
or false: there is no third state worth a ``NULL``.  ``0`` is the fail-closed
value -- a candidate is displayed only when it is proven cited.  The
``ADD COLUMN`` with a constant default is an instant operation on MariaDB.

No backfill (a deliberate deferral, not an impossibility)
--------------------------------------------------------
Every row recorded before this revision takes ``0``, so a reply delivered
before it shows no citations.  A backfill is possible: the delivered text is
kept in ``rag_chat_jobs.answer_content`` (for free text, the answer after
unknown labels were stripped), so the ``[S<selected_rank>]`` markers it carries
could be matched to the job's rows.  It was deferred on purpose: one real
question had been delivered when this revision was written, grouped markers
such as ``[S1, S2]`` were stored un-normalized before it, and a data rewrite
inside a schema revision would need its own MariaDB proof.  ``0`` is the
fail-closed value -- nothing is shown that was not proven cited -- and a
later, separately reviewed data step can still derive the flag.

Triggers are untouched
----------------------
``retrieval_results`` carries the ``BEFORE INSERT/UPDATE`` native provenance
triggers installed by ``20260930_raven_native_refs``.  ``ADD/DROP COLUMN``
does not touch a MariaDB trigger, and this revision neither drops nor creates
one; its test mirror reads ``information_schema.TRIGGERS`` before and after a
round trip and proves they are identical.

The downgrade refuses to discard recorded citations
---------------------------------------------------
Like ``20261011_library_spans``, a rollback never discards recorded
provenance: while any row has ``cited = 1`` the downgrade raises before it
changes anything.  Otherwise the column is dropped through the shared
row-size recovery (``drop_column_reclaiming_row_size``), which rebuilds the
table only on the cycle whose instant ``DROP COLUMN`` fails with ``1118``.

Offline (``--sql``) rendering
-----------------------------
The upgrade renders offline: with no live schema to inspect, it emits the
``ADD COLUMN`` unconditionally.  The downgrade refuses to render offline,
because a script cannot prove that no row is cited, and rendering the
``DROP COLUMN`` without that proof would discard recorded citations.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from scr.DB.migration import (
    drop_column_reclaiming_row_size as _drop_column_reclaiming_row_size,
    owned_table_name,
)


revision = "20261015_retrieval_cited"
down_revision = "20261014_local_identity_boundary"
branch_labels = None
depends_on = None


_COLUMN = "cited"


def _offline() -> bool:
    return op.get_context().as_sql


def _columns(bind, table: str) -> set[str]:
    return {str(item["name"]) for item in sa.inspect(bind).get_columns(table)}


def upgrade() -> None:
    """Add the per-candidate cited flag; every existing row reads as uncited."""
    table = owned_table_name("retrieval_results")
    if _offline() or _COLUMN not in _columns(op.get_bind(), table):
        op.add_column(
            table,
            sa.Column(_COLUMN, sa.Boolean(), nullable=False, server_default=sa.text("0")),
        )


def downgrade() -> None:
    """Never discard recorded citation evidence during a rollback."""
    if _offline():
        raise RuntimeError("cannot render an offline downgrade that must prove no cited retrieval evidence exists")
    bind = op.get_bind()
    table = owned_table_name("retrieval_results")
    if _COLUMN not in _columns(bind, table):
        return
    if bind.execute(sa.text(f"SELECT 1 FROM {table} WHERE {_COLUMN} = 1 LIMIT 1")).first() is not None:
        raise RuntimeError("cannot downgrade while cited retrieval evidence exists")
    _drop_column_reclaiming_row_size(bind, table, _COLUMN)
