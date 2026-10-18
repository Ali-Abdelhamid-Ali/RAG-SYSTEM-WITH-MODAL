"""Retired manifest/course-only neighbor adapter.

V2 neighbors are metadata-only QdrantBoundary.neighbors calls with a complete
TupleFilter. Text materialization requires a separate native text/rerank permit.
"""


class LibraryManifestNeighbors:
    def __init__(self, *, qdrant, hybrid_qdrant=None, deadline_seconds: float = 15.0):
        del qdrant, hybrid_qdrant
        if type(deadline_seconds) not in {int, float} or not 1 <= deadline_seconds <= 60:
            raise ValueError("library neighbor deadline must be between 1 and 60 seconds")

    def adjacent(self, *, seeds, candidates, owner_user_id, query_vector, per_seed_limit):
        del seeds, candidates, owner_user_id, query_vector, per_seed_limit
        raise ValueError("legacy_neighbor_retired: complete_tuple_filter_required")
