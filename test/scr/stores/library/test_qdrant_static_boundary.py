"""Static grep/AST census: every Qdrant content call lives in one wrapper.

The literal grep catches direct and async client usage. The AST check also
rejects aliased client imports/constructors and dynamic client-method dispatch.
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
BOUNDARY = "scr/stores/library/qdrant_boundary.py"
DATA_METHODS = {
    "query_points",
    "query_batch_points",
    "search_batch",
    "query_points_groups",
    "search_groups",
    "recommend",
    "recommend_batch",
    "discover",
    "discover_batch",
    "scroll",
    "retrieve",
    "upsert",
    "upload_points",
    "upload_collection",
    "batch_update_points",
    "set_payload",
    "overwrite_payload",
    "delete_payload",
    "clear_payload",
}


def violations(source, path):
    tree = ast.parse(source)
    errors = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            name = node.func.attr
            domain_retriever = name == "retrieve" and (path, ast.unparse(node.func.value)) in {
                ("scr/stores/Orchestration/memory_store.py", "self._retrieval_adapter"),
                ("scr/stores/library/retrieval_context.py", "self._retrieval"),
            }
            if name in DATA_METHODS and not domain_retriever:
                # The only other scroll call is the reader invoking the wrapper.
                valid_wrapper = path == BOUNDARY and ast.unparse(node.func.value) in {"self.__transport", "self"}
                if not valid_wrapper:
                    errors.append((node.lineno, name))
            if name in {"count", "delete", "search"} and ast.unparse(node.func.value) in {"self._client", "client", "qdrant", "self.__transport"} and path != BOUNDARY:
                errors.append((node.lineno, name))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"QdrantClient", "AsyncQdrantClient"}:
            if path != "scr/stores/library/v2_runtime.py":
                errors.append((node.lineno, "raw_client_construction_requires_explicit_composition"))
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("qdrant_client"):
            if any(alias.asname for alias in node.names):
                errors.append((node.lineno, "client_alias"))
    # getattr(client, 'query_points') may not evade a literal method grep.
    if re.search(r"getattr\([^\n]+['\"](?:query_points|scroll|retrieve|upsert)['\"]", source):
        errors.append((0, "dynamic_qdrant_dispatch"))
    return errors


def test_every_qdrant_call_is_routed_through_the_mandatory_tuple_wrapper():
    found = []
    for path in sorted((ROOT / "scr/stores").rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        found.extend((relative, *item) for item in violations(path.read_text(), relative))
    assert found == []


def test_static_guard_detects_a_planted_raw_search_scroll_and_dynamic_bypass():
    samples = [
        "client.query_points(query_filter=None)",
        "self._client.scroll()",
        "from qdrant_client import QdrantClient as Alias",
        "getattr(client, 'query_points')()",
        "client.upsert(points=[])",
        "client.count()",
    ]
    assert all(violations(sample, "scr/stores/library/unsafe.py") for sample in samples)
