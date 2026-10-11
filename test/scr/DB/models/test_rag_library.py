from __future__ import annotations

from scr.DB.models.rag_library import RagLibraryAudit, RagLibraryNode, RagLibraryVersion


def test_library_model_uses_restrict_parent_and_long_extraction_text() -> None:
    assert next(iter(RagLibraryNode.__table__.c.parent_id.foreign_keys)).ondelete == "RESTRICT"
    assert RagLibraryVersion.__table__.c.extracted_text.nullable is True
    profile = RagLibraryVersion.__table__.c.index_profile
    assert profile.nullable is False
    assert profile.server_default is not None
    assert {"node_id", "resource_id", "version_id"} <= set(RagLibraryAudit.__table__.c.keys())
