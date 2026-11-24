"""L7 / Harness² L16 (2026-11-10): a whole-document question also reads its table of contents.

"الكتاب ده بيتكلم عن ايه ؟" was answered with invented content: the pages
that say what a book covers (its table of contents) are left out of every
search (B14).  Only a question the turn analysis scopes to one whole
document lifts that exclusion, and only for the page kinds of a setting.
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.stores.library.contracts import LibraryConflict, SearchLease
from scr.stores.library.management import LibrarySearchCandidate
from scr.stores.library.qdrant import VECTOR_SIZE
from scr.stores.library.retrieval_context import RetrievalPolicy
from scr.stores.library.search_pipeline import HybridLibrarySearchPipeline
from scr.shared.prompts.settings import TurnAnalysisSettings, TurnSearchSettings
from test.scr.stores.library.test_retrieval_context import (  # noqa: F401 - pytest fixture
    _prepare, _profile_assembler, forbid_retrieval_http,
)


class _Embedder:
    def embed_texts(self, texts, *, timeout_seconds):
        return [SimpleNamespace(dense=(0.1,) * VECTOR_SIZE, sparse_indices=(1,), sparse_values=(0.2,))]

    def close(self):
        pass


class _Qdrant:
    def __init__(self):
        self.excluded = []

    def search_authorized_versions(self, **kwargs):
        self.excluded.append(kwargs["excluded_page_kinds"])
        return []

    def close(self):
        pass


def _search(**overrides):
    store = _Qdrant()
    candidate = LibrarySearchCandidate(
        resource_id=uuid4(), version_id=uuid4(), course_ref="course/a", chapter_ref=None, scope="public",
        lease=SearchLease(uuid4(), uuid4(), uuid4(), "holder"), index_profile="hybrid-v1",
    )
    HybridLibrarySearchPipeline(qdrant=store, embedder=_Embedder(), excluded_page_kinds=("cover", "toc", "index")).search(
        query="what does this book cover", candidates=[candidate], owner_user_id="student@example.invalid", **overrides,
    )
    return store.excluded


def test_an_ordinary_search_leaves_every_excluded_kind_out():
    assert set(_search()) == {("cover", "toc", "index")}


def test_a_whole_document_search_reads_only_the_named_kinds():
    assert set(_search(include_page_kinds=("toc",))) == {("cover", "index")}
    # A kind that is not excluded is already searched: naming it changes nothing.
    assert set(_search(include_page_kinds=("references",))) == {("cover", "toc", "index")}
    with pytest.raises(LibraryConflict, match="page-kind inclusion"):
        _search(include_page_kinds=["toc"])


def test_the_policy_takes_page_kind_names_only():
    assert RetrievalPolicy(include_page_kinds=("toc",)).include_page_kinds == ("toc",)
    with pytest.raises(LibraryConflict, match="page-kind inclusion"):
        RetrievalPolicy(include_page_kinds=("toc; drop",))


def test_the_assembler_names_the_kinds_only_when_asked(forbid_retrieval_http):
    assembler, selection, search, _ = _profile_assembler()
    _prepare(assembler, selection)
    assert "include_page_kinds" not in search.kwargs
    _prepare(assembler, selection, include_page_kinds=("toc",))
    assert search.kwargs["include_page_kinds"] == ("toc",)


def test_the_setting_and_the_turn_scope_decide():
    from scr.integrations.raven_job_service import _turn_search_arguments
    from scr.shared.prompts import turn

    def analysis(scope):
        return turn.TurnAnalysis(turn_type="study_question", refers_to_attachment=False,
                                 refers_to_selected_material=True, question_scope=scope)

    settings = TurnSearchSettings()
    assert settings.whole_document_page_kinds == ("toc",)
    whole = _turn_search_arguments(analysis("whole_document"), settings, TurnAnalysisSettings())
    assert whole == {"include_page_kinds": ("toc",), "document_overview_sources": 6}
    assert "include_page_kinds" not in _turn_search_arguments(analysis("passage"), settings, TurnAnalysisSettings())
    off = TurnSearchSettings.from_environment({"RAVEN_LIBRARY_WHOLE_DOCUMENT_PAGE_KINDS": "off",
                                               "RAVEN_LIBRARY_DOCUMENT_OVERVIEW_SOURCES": "0"})
    assert _turn_search_arguments(analysis("whole_document"), off, TurnAnalysisSettings()) == {}
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_WHOLE_DOCUMENT_PAGE_KINDS"):
        TurnSearchSettings(whole_document_page_kinds=("toc!",))


def test_the_document_overview_is_asked_only_for_a_whole_document_question():
    """L7 root fix (2026-11-19): ``RAVEN_LIBRARY_DOCUMENT_OVERVIEW_SOURCES``, off by default."""
    from scr.integrations.raven_job_service import _turn_search_arguments
    from scr.shared.prompts import turn

    def analysis(scope):
        return turn.TurnAnalysis(turn_type="study_question", refers_to_attachment=False,
                                 refers_to_selected_material=True, question_scope=scope)

    assert TurnSearchSettings().document_overview_sources == 6
    on = TurnSearchSettings.from_environment({"RAVEN_LIBRARY_DOCUMENT_OVERVIEW_SOURCES": "6"})
    assert _turn_search_arguments(analysis("whole_document"), on, TurnAnalysisSettings())["document_overview_sources"] == 6
    assert "document_overview_sources" not in _turn_search_arguments(analysis("passage"), on, TurnAnalysisSettings())
    for bad in ("21", "x"):
        with pytest.raises(ValueError, match="RAVEN_LIBRARY_DOCUMENT_OVERVIEW_SOURCES"):
            TurnSearchSettings.from_environment({"RAVEN_LIBRARY_DOCUMENT_OVERVIEW_SOURCES": bad})
