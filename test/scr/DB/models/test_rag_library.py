from __future__ import annotations

import scr.DB.models.rag_library as rag_library
from scr.DB.models.rag_library import RagLibraryNode, RagLibraryVersion


def test_library_model_uses_restrict_parent_and_long_extraction_text() -> None:
    assert next(iter(RagLibraryNode.__table__.c.parent_id.foreign_keys)).ondelete == "RESTRICT"
    assert RagLibraryVersion.__table__.c.extracted_text.nullable is True
    profile = RagLibraryVersion.__table__.c.index_profile
    assert profile.nullable is False
    assert profile.server_default is not None
    # ``rag_library_audit`` was dropped in M8.2; audit is a log line now.
    assert not hasattr(rag_library, "RagLibraryAudit")
    assert "rag_library_audit" not in rag_library.Base.metadata.tables


def test_lineage_columns_exist_in_metadata_created_sqlite_schema() -> None:
    from sqlalchemy import create_engine, inspect
    from scr.DB.external_user import external_user_table

    engine = create_engine("sqlite://")
    external_user_table.create(engine)
    for model in (RagLibraryNode, rag_library.RagLibraryResource, RagLibraryVersion):
        model.__table__.create(engine)
    assert "reindex_source_id" in {c["name"] for c in inspect(engine).get_columns("rag_library_versions")}
    assert "retitle_token" in {c["name"] for c in inspect(engine).get_columns("rag_library_resources")}
    assert "ix_l4_library_original_path" in {i["name"] for i in inspect(engine).get_indexes("rag_library_versions")}
    engine.dispose()
