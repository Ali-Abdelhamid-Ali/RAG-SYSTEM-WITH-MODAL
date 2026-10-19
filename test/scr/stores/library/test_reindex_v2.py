import hashlib
from dataclasses import replace

import pytest

from scr.stores.library.reindex_v2 import ReindexBinding, project_export, verify_equivalence
from scr.stores.library.tuple_schema import PAYLOAD_FIELDS, RetrievalRefused
from test.scr.stores.library.v2_support import SCHEMA, VECTOR, resource


def export():
    return {
        "resource_id": "old-resource",
        "version_id": "old-version",
        "chunk_index": 0,
        "text": "TEST-CANARY",
        "text_digest": hashlib.sha256(b"TEST-CANARY").hexdigest(),
        "source_name": "PII-TEST-CANARY",
        "owner_user_id": "owner@example.invalid",
    }


def project(**overrides):
    return project_export(
        **{"old_payload": export(), "vector": VECTOR, "binding": ReindexBinding("old-resource", "old-version", resource()), "old_schema": SCHEMA, "new_schema": SCHEMA, "chunk_index": 0, **overrides}
    )


def test_reindex_equivalence_preserves_vector_and_digest_and_removes_all_plaintext_and_pii():
    point, raw = project()
    assert raw == b"TEST-CANARY" and set(point.payload) == PAYLOAD_FIELDS
    assert point.dense == VECTOR and point.payload["chunk_digest"] == export()["text_digest"]
    assert "CANARY" not in repr(point) and "@" not in repr(point)
    assert verify_equivalence(projected=[point], actual=[point]) == 1
    for bad in (replace(point, dense=(0.2,) * 1024), replace(point, payload={**point.payload, "semester": "wrong"})):
        with pytest.raises(RetrievalRefused, match="reindex_equivalence_failed"):
            verify_equivalence(projected=[point], actual=[bad])


@pytest.mark.parametrize("old_schema", [None, replace(SCHEMA, model_digest="c" * 64), replace(SCHEMA, tokenizer_digest="d" * 64)])
def test_unknown_model_or_tokenizer_provenance_requires_reembedding_despite_dimension(old_schema):
    with pytest.raises(RetrievalRefused, match="reembedding_required"):
        project(old_schema=old_schema)


@pytest.mark.parametrize("changes", [{"resource_id": "wrong"}, {"version_id": "wrong"}, {"chunk_index": 1}, {"text_digest": "f" * 64}])
def test_unproven_sql_binding_or_text_digest_refuses_migration(changes):
    with pytest.raises(RetrievalRefused):
        project(old_payload={**export(), **changes})
