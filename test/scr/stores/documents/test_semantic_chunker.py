import math
import re

import pytest
from langchain_core.documents import Document

import scr.stores.documents.semantic_chunker as module
from scr.stores.documents.semantic_chunker import SemanticDocumentChunker, SemanticChunkPolicy


def test_guarded_semantic_embedding_rechecks_deadline_before_provider_dispatch(monkeypatch):
    calls = []
    class Guarded:
        def __call__(self, texts): return [[1.0] for _ in texts]
        def embed_with_dispatch_guard(self, texts, *, before_dispatch):
            before_dispatch(); calls.append(texts); return [[1.0] for _ in texts]
    ticks = iter((0.0, 1.0))
    monkeypatch.setattr(module, 'monotonic', lambda: next(ticks))
    bounded = module._BoundedEmbeddings(Guarded(), lambda _: 1, 8, 8192, deadline=0.5)
    with pytest.raises(TimeoutError, match='deadline'):
        bounded.embed_documents(['sentence'])
    assert calls == []


class Native:
    """Deterministic stand-in used to test our adapter, not LangChain itself."""

    emitted = None
    embedding_inputs = ()

    def __init__(self, *, embeddings, **kwargs):
        self.embeddings = embeddings
        self.kwargs = kwargs
        type(self).created = self

    def split_text(self, text):
        values = list(type(self).embedding_inputs)
        if values:
            self.embeddings.embed_documents(values)
        if type(self).emitted is not None:
            return list(type(self).emitted)
        return [" ".join(re.split(r"(?<=[.?!])\s+", text))]


def make(monkeypatch, **options):
    # These tests pin the native-proposal path (alignment, caps, budgets), so
    # they run the pre-F9 ``advisory`` minimum; ``merge`` has its own tests below.
    options.setdefault("min_tokens_mode", "advisory")
    monkeypatch.setattr(module, "_native_semantic_chunker_class", lambda: Native)
    monkeypatch.setattr(module, "package_version", lambda _: "0.4.2")
    calls = []

    def embed(texts):
        calls.append(list(texts))
        return [[1.0, 0.0] for _ in texts]

    chunker = SemanticDocumentChunker(
        embed=embed,
        token_count=lambda text: len(text.split()),
        embedding_revision="test-only",
        tokenizer_revision="test-only",
        policy=SemanticChunkPolicy(**options),
    )
    return chunker, calls


def test_native_output_is_monotonically_aligned_to_raw_cross_page_text(monkeypatch):
    docs = [
        Document(page_content="Myopia is often diagnosed in", metadata={"source": "a", "page": 0}),
        Document(page_content="children between 8 and 12 years. Treatment follows.", metadata={"source": "a", "page": 1}),
    ]
    Native.emitted = ["Myopia is often diagnosed in children between 8 and 12 years. Treatment follows."]
    Native.embedding_inputs = ()
    chunker, calls = make(monkeypatch, min_tokens=1, max_tokens=50)
    chunks = chunker.split(docs)

    assert calls == []
    assert "".join(chunk.page_content for chunk in chunks) == "Myopia is often diagnosed in\n\nchildren between 8 and 12 years. Treatment follows."
    assert chunks[0].metadata["pages"] == [0, 1]
    assert chunks[0].metadata["page"] is None
    assert chunks[0].metadata["chunking"]["algorithm"] == "langchain-experimental-semantic-v1"
    assert chunks[0].metadata["chunking"]["langchain_experimental_version"] == "0.4.2"
    assert Native.created.kwargs["breakpoint_threshold_type"] == "percentile"
    assert Native.created.kwargs["breakpoint_threshold_amount"] == 95.0
    assert Native.created.kwargs["buffer_size"] == 1


def test_native_embedding_requests_are_bounded_to_eight(monkeypatch):
    Native.emitted = ["One. Two. Three."]
    Native.embedding_inputs = tuple(f"window {index}" for index in range(17))
    chunker, calls = make(monkeypatch, min_tokens=1, max_tokens=50, batch_size=8)
    chunks = chunker.split([Document(page_content="One. Two. Three.")])

    assert len(chunks) == 1
    assert [len(batch) for batch in calls] == [8, 8, 1]
    assert all(len(batch) <= 8 for batch in calls)


def test_native_window_over_token_budget_fails_before_provider_call(monkeypatch):
    Native.emitted = ["one two three"]
    Native.embedding_inputs = ("one two three",)
    chunker, calls = make(monkeypatch, min_tokens=1, max_tokens=10, embedding_max_tokens=2)

    with pytest.raises(ValueError, match="window exceeds"):
        chunker.split([Document(page_content="one two three")])
    assert calls == []


def test_one_native_sentence_skips_embeddings_and_exact_cap_preserves_raw_text(monkeypatch):
    text = ("قصر النظر يحتاج توضيحاً " * 70) + "النهاية"
    Native.emitted = [text]
    Native.embedding_inputs = ()
    chunker, calls = make(monkeypatch, min_tokens=4, max_tokens=10)
    chunks = chunker.split([Document(page_content=text, metadata={"page": 3})])

    assert calls == []
    assert "".join(chunk.page_content for chunk in chunks) == text
    assert all(chunk.metadata["token_count"] <= 10 for chunk in chunks)
    assert any(chunk.metadata["boundary_reason"] == "token_cap" for chunk in chunks)
    # min_tokens is advisory after LangChain's semantic grouping; the short
    # final cap remainder is retained rather than silently merged or dropped.
    assert chunks[-1].metadata["token_count"] < 4


def test_repeated_sentence_alignment_is_sequential_not_substring_search(monkeypatch):
    text = "Repeat sentence. Repeat sentence. Different sentence."
    Native.emitted = ["Repeat sentence. Repeat sentence.", "Different sentence."]
    Native.embedding_inputs = ()
    chunker, _ = make(monkeypatch, min_tokens=1, max_tokens=50)
    chunks = chunker.split([Document(page_content=text)])

    assert [chunk.page_content for chunk in chunks] == ["Repeat sentence. Repeat sentence.", " Different sentence."]
    assert "".join(chunk.page_content for chunk in chunks) == text


def test_mismatched_native_normalization_fails_closed(monkeypatch):
    Native.emitted = ["Altered sentence."]
    Native.embedding_inputs = ()
    chunker, _ = make(monkeypatch, min_tokens=1, max_tokens=50)

    with pytest.raises(ValueError, match="cannot preserve"):
        chunker.split([Document(page_content="Original sentence.")])


@pytest.mark.parametrize("key", ["source", "version_id", "resource_id", "owner_user_id", "chapter_ref", "course_ref"])
def test_no_cross_scope_merge(monkeypatch, key):
    Native.emitted = ["First. Second."]
    Native.embedding_inputs = ()
    chunker, _ = make(monkeypatch)
    with pytest.raises(ValueError, match="one source"):
        chunker.split([Document(page_content="First.", metadata={key: "a"}), Document(page_content="Second.", metadata={key: "b"})])


@pytest.mark.parametrize("vectors", [[], [[0, 0]], [[math.nan, 1]], [[1, 0], [1]]])
def test_invalid_embedding_fails_closed(monkeypatch, vectors):
    Native.emitted = ["One sentence. Another topic."]
    Native.embedding_inputs = ("window",)
    chunker, _ = make(monkeypatch, min_tokens=1, max_tokens=40)
    chunker.embed = lambda _: vectors
    with pytest.raises(ValueError, match="embedding"):
        chunker.split([Document(page_content="One sentence. Another topic.")])


def test_resource_limit_before_provider(monkeypatch):
    Native.emitted = ["One. Two. Three."]
    Native.embedding_inputs = ("must not run",)
    chunker, calls = make(monkeypatch, max_units=2)
    with pytest.raises(ValueError, match="unit budget"):
        chunker.split([Document(page_content="One. Two. Three.")])
    assert calls == []


def test_wrong_installed_experimental_version_fails_before_native_or_provider(monkeypatch):
    Native.emitted = ["One."]
    Native.embedding_inputs = ("unexpected",)
    chunker, calls = make(monkeypatch, min_tokens=1, max_tokens=10)
    chunker.langchain_experimental_version = "0.4.1"
    with pytest.raises(ValueError, match="pinned langchain"):
        chunker.split([Document(page_content="One.")])
    assert calls == []


def test_exact_cap_prefers_a_complete_sentence_before_word_fallback(monkeypatch):
    text = "One two. Three four five six."
    Native.emitted = [text]
    Native.embedding_inputs = ()
    chunker, _ = make(monkeypatch, min_tokens=1, max_tokens=3)
    chunks = chunker.split([Document(page_content=text)])
    assert [chunk.page_content for chunk in chunks] == ["One two. ", "Three four five ", "six."]
    assert [chunk.metadata["forced_sentence_split"] for chunk in chunks] == [False, True, False]
    assert "".join(chunk.page_content for chunk in chunks) == text


def test_exact_cap_does_not_treat_decimal_punctuation_as_a_sentence_boundary(monkeypatch):
    text = "Value is 3.5 and continues. Next."
    Native.emitted = [text]
    Native.embedding_inputs = ()
    chunker, _ = make(monkeypatch, min_tokens=1, max_tokens=4)
    chunks = chunker.split([Document(page_content=text)])
    assert chunks[0].page_content == "Value is 3.5 and "
    assert chunks[0].metadata["forced_sentence_split"] is True
    assert "".join(chunk.page_content for chunk in chunks) == text


def test_oversized_sentence_windows_split_at_words_without_losing_source():
    from time import monotonic
    from scr.stores.documents.semantic_chunker import _bounded_semantic_sentences, SemanticChunkPolicy
    text = ' '.join(f'word{i}' for i in range(100)) + '. End.'
    policy = SemanticChunkPolicy(min_tokens=1, max_tokens=8, embedding_max_tokens=8)
    sentences = _bounded_semantic_sentences(text, lambda value: len(value.split()), policy, monotonic()+10)
    assert ' '.join(' '.join(sentences).split()) == ' '.join(text.split())
    for i in range(len(sentences)):
        assert len(' '.join(sentences[max(0,i-1):i+2]).split()) <= 8


# -- F9 (2026-11-05): ``min_tokens_mode="merge"`` ---------------------------------


def test_default_minimum_mode_is_merge():
    assert SemanticChunkPolicy().min_tokens_mode == "merge"
    assert module.MIN_TOKENS_MODES == ("advisory", "merge")


def test_unknown_minimum_mode_is_refused():
    with pytest.raises(ValueError, match="advisory or merge"):
        SemanticChunkPolicy(min_tokens_mode="strict")


def test_short_document_is_one_chunk_without_any_embedding_call(monkeypatch):
    text = "Heading line.\n\nFirst idea here. Second idea. The code is X-1."
    Native.emitted = ["Heading line.", "First idea here. Second idea.", "The code is X-1."]
    Native.embedding_inputs = ("would", "embed")
    chunker, calls = make(monkeypatch, min_tokens_mode="merge", min_tokens=4, max_tokens=50)
    if hasattr(Native, "created"):
        monkeypatch.delattr(Native, "created")
    chunks = chunker.split([Document(page_content=text, metadata={"source": "notes.txt"})])

    assert [chunk.page_content for chunk in chunks] == [text]
    assert chunks[0].metadata["boundary_reason"] == "whole_document"
    assert chunks[0].metadata["start"] == 0 and chunks[0].metadata["end"] == len(text)
    assert chunks[0].metadata["chunking"]["policy"]["min_tokens_mode"] == "merge"
    assert calls == []
    assert not hasattr(Native, "created")


def test_undersized_group_joins_its_neighbour_within_the_cap(monkeypatch):
    heading = "Course / Chapter / Lesson."
    body = " ".join(f"w{i}" for i in range(30)) + "."
    tail = " ".join(f"t{i}" for i in range(30)) + "."
    text = f"{heading} {body} {tail} Bye."
    Native.emitted = [heading, body, f"{tail} Bye."]
    Native.embedding_inputs = ()
    chunker, _ = make(monkeypatch, min_tokens_mode="merge", min_tokens=10, max_tokens=40)
    chunks = chunker.split([Document(page_content=text)])

    assert [chunk.page_content.strip() for chunk in chunks] == [f"{heading} {body}", f"{tail} Bye."]
    assert [chunk.metadata["boundary_reason"] for chunk in chunks] == ["min_tokens_merge", "langchain_semantic"]
    assert all(chunk.metadata["token_count"] <= 40 for chunk in chunks)
    assert "".join(chunk.page_content for chunk in chunks) == text
    assert [chunk.metadata["chunk_index"] for chunk in chunks] == [0, 1]


def test_trailing_undersized_group_joins_the_previous_one(monkeypatch):
    body = " ".join(f"w{i}" for i in range(30)) + "."
    text = f"{body} Short end."
    Native.emitted = [body, "Short end."]
    Native.embedding_inputs = ()
    chunker, _ = make(monkeypatch, min_tokens_mode="merge", min_tokens=5, max_tokens=31)
    chunks = chunker.split([Document(page_content=text)])

    # 32 words do not fit 31 tokens, so the whole-document rule does not apply
    # and the join is refused too: the cap always wins over the minimum.
    assert [chunk.page_content.strip() for chunk in chunks] == [body, "Short end."]

    chunker, _ = make(monkeypatch, min_tokens_mode="merge", min_tokens=5, max_tokens=33)
    Native.emitted = [body, "Short end.", " ".join(f"z{i}" for i in range(30)) + "."]
    text = f"{body} Short end. {Native.emitted[2]}"
    chunks = chunker.split([Document(page_content=text)])
    assert [chunk.page_content.strip() for chunk in chunks] == [f"{body} Short end.", Native.emitted[2]]
    assert chunks[0].metadata["boundary_reason"] == "min_tokens_merge"


def test_advisory_mode_keeps_the_old_split(monkeypatch):
    text = "Heading line. First idea here. The code is X-1."
    Native.emitted = ["Heading line.", "First idea here. The code is X-1."]
    Native.embedding_inputs = ()
    chunker, _ = make(monkeypatch, min_tokens_mode="advisory", min_tokens=4, max_tokens=50)
    chunks = chunker.split([Document(page_content=text)])
    assert [chunk.page_content.strip() for chunk in chunks] == ["Heading line.", "First idea here. The code is X-1."]


def test_merge_never_moves_a_page_span(monkeypatch):
    docs = [
        Document(page_content="Title page.", metadata={"source": "a", "page": 0}),
        Document(page_content="Body text on the second page.", metadata={"source": "a", "page": 1}),
    ]
    Native.emitted = ["Title page.", "Body text on the second page."]
    Native.embedding_inputs = ()
    chunker, _ = make(monkeypatch, min_tokens_mode="merge", min_tokens=4, max_tokens=50)
    chunks = chunker.split(docs)
    assert len(chunks) == 1
    assert chunks[0].metadata["pages"] == [0, 1]
    assert chunks[0].metadata["source_spans"] == [
        {"page": 0, "start": 0, "end": 11},
        {"page": 1, "start": 13, "end": 42},
    ]


def _bag_of_words(texts):
    import hashlib

    vectors = []
    for text in texts:
        vector = [0.0] * 64
        for word in text.lower().split():
            vector[int(hashlib.md5(word.encode()).hexdigest(), 16) % 64] += 1.0
        vectors.append(vector)
    return vectors


@pytest.mark.parametrize("mode, expected_chunks", [("advisory", 2), ("merge", 1)])
def test_canary_lesson_note_with_the_real_langchain_splitter(monkeypatch, mode, expected_chunks):
    """F9: the production canary question cited the path line, not the code.

    The upstream percentile breakpoint always cuts a text of three or more
    sentences at its largest distance, so under ``advisory`` a 37-word note
    becomes a path-and-intro chunk and a code chunk.  ``merge`` keeps it whole.
    """

    import warnings

    from scr.stores.documents.html_text import build_lesson_notes_file

    monkeypatch.setattr(module, "package_version", lambda _: "0.4.2")
    notes = build_lesson_notes_file(
        "Assistant Canary / Assistant Canary Chapter / Assistant Canary Lesson.\n\n"
        "This lesson exists only to test the study assistant.\n\n"
        "The code written in this lesson is ASSISTANT-CANARY-7Q2K.\n\n"
        "Students can ignore it.",
        "editorjs_text",
    )
    text = notes.content.decode("utf-8")
    chunker = SemanticDocumentChunker(
        embed=_bag_of_words, token_count=lambda value: len(value.split()),
        embedding_revision="test-only", tokenizer_revision="test-only",
        policy=SemanticChunkPolicy(min_tokens_mode=mode),
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        chunks = chunker.split([Document(page_content=text, metadata={"source": "notes.txt"})])

    assert len(chunks) == expected_chunks
    assert "".join(chunk.page_content for chunk in chunks) == text
    with_code = [chunk.page_content for chunk in chunks if "ASSISTANT-CANARY-7Q2K" in chunk.page_content]
    with_path = [chunk.page_content for chunk in chunks if "Assistant Canary Lesson" in chunk.page_content]
    assert (with_code == with_path) is (mode == "merge")


# B5 (release 2026-11-08): the Arabic question mark and semicolon end a sentence.

def test_arabic_question_mark_and_semicolon_split_sentences():
    text = "ما هو القلب؟ هو عضو عضلي؛ يضخ الدم. What is it? A pump! Dose 3.5 mg"
    assert re.split(module._SENTENCE_SPLIT_REGEX, text) == [
        "ما هو القلب؟", "هو عضو عضلي؛", "يضخ الدم.", "What is it?", "A pump!", "Dose 3.5 mg",
    ]
    assert module.SENTENCE_TERMINATORS == ".?!؟؛"


def test_the_hard_cap_boundary_accepts_an_arabic_terminator_but_not_a_decimal():
    text = "الجملة الأولى؛ الجملة الثانية 3.5 مستمرة"
    boundary = module._last_sentence_boundary(text, 0, len(text))
    assert text[:boundary].rstrip().endswith("؛")


def test_the_chunker_records_its_sentence_split_version():
    chunker = SemanticDocumentChunker(embed=lambda texts: [], token_count=len,
                                      embedding_revision="e", tokenizer_revision="t")
    assert chunker.provenance["sentence_split"] == module.SENTENCE_SPLIT_VERSION == "latin-arabic-v2"


def test_a_list_marker_is_not_a_sentence_end_when_lists_are_kept() -> None:
    """Plan 2026-11-19 (4.3): production cut «… three layers are: 1.» from its list."""
    import re

    from scr.stores.documents.semantic_chunker import (
        _SENTENCE_SPLIT_REGEX, _SENTENCE_SPLIT_REGEX_LISTS, _last_sentence_boundary,
    )

    text = (
        "Histologically the retina consists of 10 layers.\n"
        "The most important three layers are:\n1. Inner receptor cell layer (rods & cones)\n"
        "2. Intermediate layer of bipolar neurons\n3. Ganglion cells. The macula has cones."
    )
    old = re.split(_SENTENCE_SPLIT_REGEX, text)
    assert any(part.endswith("are:\n1.") for part in old)
    kept = re.split(_SENTENCE_SPLIT_REGEX_LISTS, text)
    assert kept == [
        "Histologically the retina consists of 10 layers.",
        "The most important three layers are:\n1. Inner receptor cell layer (rods & cones)\n"
        "2. Intermediate layer of bipolar neurons\n3. Ganglion cells.",
        "The macula has cones.",
    ]
    # The token cap never picks a list marker as the last boundary either.
    end = text.index("Inner")
    assert text[_last_sentence_boundary(text, 0, end) - 3:].startswith("1. ")
    assert _last_sentence_boundary(text, 0, end, keep_list_markers=True) == text.index("The most")
    # An ordinary number closing a sentence still ends it; a colon list on one line is kept whole.
    assert re.split(_SENTENCE_SPLIT_REGEX_LISTS, "The total is 15. Next one.") == ["The total is 15.", "Next one."]
    assert re.split(_SENTENCE_SPLIT_REGEX_LISTS, "Layers are: 1. rods and cones.") == ["Layers are: 1. rods and cones."]
    # Inside a line, "2." after a word reads like a sentence ending in a number: still a split.
    assert len(re.split(_SENTENCE_SPLIT_REGEX_LISTS, "Layers are: 1. rods 2. cones.")) == 2
    assert re.split(_SENTENCE_SPLIT_REGEX_LISTS, "Tunics:\na. pigmented layer\nb. nervous layer.") == [
        "Tunics:\na. pigmented layer\nb. nervous layer.",
    ]


def test_keeping_lists_is_recorded_in_the_chunking_provenance() -> None:
    from scr.stores.documents.semantic_chunker import (
        SENTENCE_SPLIT_VERSION, SENTENCE_SPLIT_VERSION_LISTS, SemanticDocumentChunker,
    )

    def chunker(keep):
        return SemanticDocumentChunker(
            embed=lambda texts: [[1.0] for _ in texts], token_count=lambda text: len(text.split()),
            embedding_revision="e", tokenizer_revision="t", keep_list_markers=keep,
        )

    assert chunker(False).provenance["sentence_split"] == SENTENCE_SPLIT_VERSION
    assert chunker(True).provenance["sentence_split"] == SENTENCE_SPLIT_VERSION_LISTS
    assert chunker(False).fingerprint != chunker(True).fingerprint


def test_a_list_longer_than_one_chunk_is_cut_at_the_start_of_an_item_line() -> None:
    """Review 2026-11-19: with list markers kept, a long list still gets a clean cut."""
    from scr.stores.documents.semantic_chunker import _apply_exact_token_cap

    lines = [f"{index}. item number {index} has several words in it" for index in range(1, 41)]
    text = "The causes are:\n" + "\n".join(lines)
    pieces = _apply_exact_token_cap(
        text, [(0, len(text))], lambda value: len(value.split()), 60, float("inf"), keep_list_markers=True,
    )
    assert len(pieces) > 1
    for _start, end, _capped, _forced in pieces[:-1]:
        # Each cut lands right before an item number, never inside a word.
        assert text[end - 1] == "\n" and text[end].isdigit()
