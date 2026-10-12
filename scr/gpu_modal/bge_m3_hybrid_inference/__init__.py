"""Pinned BAAI/bge-m3 hybrid provenance (``model_provenance``); no serving app.

The standalone hybrid serving app was deleted on 2026-10-11:
``/v1/hybrid/embeddings`` is served by ``rag-query-path-inference``
(``scr/gpu_modal/query_path_inference``).  ``prepare2`` and the library still
read the pinned provenance published here.
"""
