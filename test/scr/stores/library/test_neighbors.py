"""Complete v2 tuple neighbors; legacy partial scopes are refused."""

import pytest

from scr.stores.library.neighbors import LibraryManifestNeighbors


@pytest.mark.parametrize("hybrid", [False, True])
def test_v2_neighbors_keep_complete_seed_tuple_and_return_no_plaintext(hybrid):
    from test.scr.stores.library.v2_support import SCHEMA, VECTOR, index, point, resource, scope

    boundary, _ = index()
    allowed = resource()
    crossed = resource(semester_id="other")
    collection = SCHEMA.collection("academic", hybrid=hybrid)
    for item in (allowed, crossed):
        boundary.upsert_readback(collection=collection, scope=scope(item), points=[point(item, index=i) for i in range(3)], hybrid=hybrid)
    seed = next(c for c in boundary.search(collection=collection, scope=scope(allowed), dense=VECTOR, hybrid=hybrid) if c.chunk_index == 1)
    adjacent = boundary.neighbors(seed=seed, scope=scope(allowed), hybrid=hybrid)
    assert {c.chunk_index for c in adjacent} == {0, 2}
    assert all(c.resource == allowed and "text" not in c.__dict__ for c in adjacent)
    from scr.stores.library.tuple_schema import RetrievalRefused

    with pytest.raises(RetrievalRefused, match="complete_tuple_filter_required"):
        boundary.neighbors(seed=seed, hybrid=hybrid)
    with pytest.raises(RetrievalRefused, match="tuple_filter_crossed"):
        boundary.neighbors(seed=seed, scope=scope(crossed), hybrid=hybrid)


@pytest.mark.parametrize("query_vector", [None, (0.1,) * 1024])
@pytest.mark.parametrize("owner", ["owner-test", "other", ""])
def test_retired_course_only_neighbors_refuse_before_touching_dense_or_hybrid_clients(query_vector, owner):
    class NoIO:
        def __getattr__(self, name):
            pytest.fail("legacy neighbor I/O forbidden")

    neighbors = LibraryManifestNeighbors(qdrant=NoIO(), hybrid_qdrant=NoIO())
    with pytest.raises(ValueError, match="legacy_neighbor_retired: complete_tuple_filter_required"):
        neighbors.adjacent(seeds=[object()], candidates=[object()], owner_user_id=owner, query_vector=query_vector, per_seed_limit=2)
