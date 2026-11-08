"""The text a chunk is embedded as (B6, release 2026-11-08).

A chunk of a lesson note often never names its own subject: "the second
stage lasts ten days" says nothing of the course, the chapter or the lesson it
belongs to, so a question that names them cannot find it.  With the context
header on, the text sent to the embedding model is::

    <course> — <chapter> — <lesson> — <book>
    <chunk text>

and the stored payload stays exactly the chunk: ``payload.text`` and its
``text_digest`` never change, so citations, neighbours and the answer prompt
see the same text as before.  Only the vector differs, and the point records
which text it was made from (``embedding_text_version``).

A private file has no book title in the header: its title is usually the
student's file name, which never leaves the database (see
``ClaimedIndexContext.resource_title``).

``RAVEN_LIBRARY_EMBED_CONTEXT_HEADER`` (``off``|``on``, default ``off``) turns
the header on for indexing; it takes effect for the vectors of a version only
when that version is indexed again (B8's one full re-index).
``RAVEN_LIBRARY_RERANK_CONTEXT_HEADER`` (``off``|``on``, default ``off``) is the
same choice for the reranker's passage text, kept off until it is measured.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import os
from typing import Literal, get_args

__all__ = [
    "EMBED_CONTEXT_HEADER_ENV",
    "EmbeddingTextContext",
    "EmbeddingTextSettings",
    "EmbeddingTextVersion",
    "HEADER_SEPARATOR",
    "MAX_HEADER_TITLE_CHARS",
    "RERANK_CONTEXT_HEADER_ENV",
    "embedding_text",
    "embedding_text_version",
    "header_title",
]

EMBED_CONTEXT_HEADER_ENV = "RAVEN_LIBRARY_EMBED_CONTEXT_HEADER"
RERANK_CONTEXT_HEADER_ENV = "RAVEN_LIBRARY_RERANK_CONTEXT_HEADER"

ContextHeaderMode = Literal["off", "on"]
#: Which text a point's vector was made from, recorded in its payload.
EmbeddingTextVersion = Literal["chunk-only-v1", "context-header-v1"]
EMBEDDING_TEXT_VERSIONS: frozenset[str] = frozenset(get_args(EmbeddingTextVersion))

#: The longest title one header part keeps; a longer one is cut with an
#: ellipsis.  The one shared bound for a title placed in model input (the
#: answer prompt's source header uses the same number).
MAX_HEADER_TITLE_CHARS = 160
HEADER_SEPARATOR = " — "


def header_title(value: str) -> str:
    """One title as it appears in a header: whitespace collapsed, bounded."""

    value = " ".join(value.split())
    if len(value) <= MAX_HEADER_TITLE_CHARS:
        return value
    return value[: MAX_HEADER_TITLE_CHARS - 1].rstrip() + "…"


@dataclass(frozen=True, slots=True)
class EmbeddingTextSettings:
    embed_context_header: bool = False
    rerank_context_header: bool = False

    def __post_init__(self) -> None:
        for name, value in ((EMBED_CONTEXT_HEADER_ENV, self.embed_context_header),
                            (RERANK_CONTEXT_HEADER_ENV, self.rerank_context_header)):
            if not isinstance(value, bool):
                raise ValueError(f"{name} must be off or on")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "EmbeddingTextSettings":
        env = os.environ if environ is None else environ

        def mode(name: str) -> bool:
            raw = (env.get(name) or "off").strip().lower()
            if raw not in get_args(ContextHeaderMode):
                raise ValueError(f"{name} must be off or on")
            return raw == "on"

        return cls(embed_context_header=mode(EMBED_CONTEXT_HEADER_ENV),
                   rerank_context_header=mode(RERANK_CONTEXT_HEADER_ENV))


@dataclass(frozen=True, slots=True)
class EmbeddingTextContext:
    """The display titles a chunk's header names; any of them may be missing."""

    course_title: str | None = None
    chapter_title: str | None = None
    lesson_title: str | None = None
    book_title: str | None = None

    @classmethod
    def for_index(cls, context: object) -> "EmbeddingTextContext":
        """From a ``ClaimedIndexContext``: a private file never names its title."""

        scope = getattr(context, "scope", None)
        return cls(
            course_title=getattr(context, "course_title", None),
            chapter_title=getattr(context, "chapter_title", None),
            lesson_title=getattr(context, "lesson_title", None),
            book_title=getattr(context, "resource_title", None) if scope == "public" else None,
        )

    def header(self) -> str:
        parts = []
        for value in (self.course_title, self.chapter_title, self.lesson_title, self.book_title):
            if isinstance(value, str) and value.strip():
                title = header_title(value)
                if title not in parts:  # a lesson titled like its book is named once
                    parts.append(title)
        return HEADER_SEPARATOR.join(parts)


def embedding_text_version(enabled: bool) -> EmbeddingTextVersion:
    return "context-header-v1" if enabled else "chunk-only-v1"


def embedding_text(chunk_text: str, context: EmbeddingTextContext, *, enabled: bool) -> str:
    """The text sent to the embedding model for one chunk; the chunk itself when off."""

    if not enabled:
        return chunk_text
    header = context.header()
    return f"{header}\n{chunk_text}" if header else chunk_text
