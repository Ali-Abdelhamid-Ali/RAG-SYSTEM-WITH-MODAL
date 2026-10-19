"""The library's read port onto the university LMS (M13, T7 -> T12).

The LMS sync worker (T12, ``library``) reads the catalogue, a lesson body and
an attachment's bytes through this port; the signed bridge client that
satisfies it is ``scr/integrations/lms_reader.py`` (``FrappeLmsReader``,
``raven``), and the composition root wires one to the other.

The port is generic over the page and lesson types on purpose.  Naming the
``lms_contract`` models here would add a ``library -> raven`` import edge,
which ``module_independence`` counts even in the sanctioned direction, for a
file that only declares a shape.  The consumer binds the parameters, e.g.
``LmsContentReader[LmsCatalogPage, LmsLessonContent]``, in the module that
already depends on the contract.

Every method fails closed with the reader's own fixed errors
(``LmsReaderUnavailable`` for a transient outage, ``LmsReaderRejected`` for
anything the bridge refused or answered outside the contract); an
implementation never returns a partial catalogue or a partial file.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Generic, Protocol, TypeVar, runtime_checkable

__all__ = ["LmsContentReader"]

PageT_co = TypeVar("PageT_co", covariant=True)
LessonT_co = TypeVar("LessonT_co", covariant=True)


@runtime_checkable
class LmsContentReader(Generic[PageT_co, LessonT_co], Protocol):
    """Bounded, validated reads of the LMS through the bridge."""

    def catalog_pages(self) -> Iterator[PageT_co]:
        """Every catalogue page in order, until the bridge's cursor is null.

        A cursor that repeats or does not advance raises instead of stopping,
        so a consumer never mistakes a truncated catalogue for a complete one.
        """
        ...

    def lesson_content(self, lesson: str) -> LessonT_co:
        """One lesson's body and its indexable attachments."""
        ...

    def file_bytes(self, file: str, size: int, *, digest: str | None = None) -> bytes:
        """All ``size`` bytes of one listed attachment, verified against ``digest`` when given."""
        ...
