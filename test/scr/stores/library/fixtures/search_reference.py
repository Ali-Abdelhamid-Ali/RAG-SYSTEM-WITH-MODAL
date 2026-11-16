"""Load exact search logic from the first preserved post-split source.

Only selected definitions execute: old modules import APIs since removed. The
historical search receives today's compatible contracts and the historical RRF
and payload validator. Full module environments are not reconstructed.
"""
from __future__ import annotations

import ast
from hashlib import sha256
from pathlib import Path

import scr.stores.library.hybrid_qdrant as hybrid
import scr.stores.library.search_pipeline as search

_DIR = Path(__file__).parent
_HASHES = {
    "search_3ac8ea9.py.txt": "1c01676a24496c110f21866a23d5a62d5c740ca6efe6c1cccb45c49f34b0875e",
    "hybrid_3ac8ea9.py.txt": "85068f4758bcd29bc3f0283cd98e8ade47678e5c8dd9f90b49c99a3d22f617d2",
}


def _tree(name):
    source = (_DIR / name).read_bytes()
    assert sha256(source).hexdigest() == _HASHES[name], "historical source changed"
    return ast.parse(source)


def _execute(nodes, namespace):
    future = ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0)
    module = ast.fix_missing_locations(ast.Module(body=[future, *nodes], type_ignores=[]))
    exec(compile(module, "<historical-3ac8ea9>", "exec"), namespace)


def historical_search_class():
    hybrid_tree = _tree("hybrid_3ac8ea9.py.txt")
    store = next(n for n in hybrid_tree.body if isinstance(n, ast.ClassDef) and n.name == "LibraryHybridQdrantStore")
    payload = next(n for n in store.body if isinstance(n, ast.FunctionDef) and n.name == "_validate_payload")
    frozen_store = ast.ClassDef(name=store.name, bases=[], keywords=[], body=[payload],
                               decorator_list=[], type_params=store.type_params)
    fusion_names = {"_validate_fusion_hit", "fuse_global_rrf"}
    fusion_nodes = [n for n in hybrid_tree.body if isinstance(n, ast.FunctionDef) and n.name in fusion_names]
    hybrid_ns = vars(hybrid).copy()
    _execute([frozen_store, *fusion_nodes], hybrid_ns)

    search_tree = _tree("search_3ac8ea9.py.txt")
    names = {"_validated_search_profile", "_is_safe_qdrant_read_failure", "_safe_qdrant_read", "HybridLibrarySearchExecution", "HybridLibrarySearchPipeline"}
    nodes = [n for n in search_tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in names]
    search_ns = vars(search).copy()
    search_ns["fuse_global_rrf"] = hybrid_ns["fuse_global_rrf"]
    _execute(nodes, search_ns)
    return search_ns["HybridLibrarySearchPipeline"]
