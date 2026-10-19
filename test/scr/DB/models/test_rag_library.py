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
