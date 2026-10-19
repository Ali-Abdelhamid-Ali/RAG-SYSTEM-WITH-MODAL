"""The library's LMS read port: a pure declaration with no first-party import."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import scr.stores.library.lms_ports as lms_ports
from scr.stores.library.lms_ports import LmsContentReader


class _Fake:
    def catalog_pages(self) -> Iterator[str]:
        yield "page"

    def lesson_content(self, lesson: str) -> str:
        return lesson

    def file_bytes(self, file: str, size: int, *, digest: str | None = None) -> bytes:
        return b"x" * size


class _NoFiles:
    def catalog_pages(self) -> Iterator[str]:
        yield "page"

    def lesson_content(self, lesson: str) -> str:
        return lesson


def test_a_structural_reader_satisfies_the_port_and_a_partial_one_does_not() -> None:
    assert isinstance(_Fake(), LmsContentReader)
    assert not isinstance(_NoFiles(), LmsContentReader)
    reader: LmsContentReader[str, str] = _Fake()
    assert list(reader.catalog_pages()) == ["page"]


def test_the_port_imports_nothing_first_party() -> None:
    """Naming the ``lms_contract`` models here would add a ``library -> raven`` edge."""

    tree = ast.parse(Path(lms_ports.__file__).read_text(encoding="utf-8"))
    modules = [
        node.module or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    ] + [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    assert modules, "the scan found no import at all"
    assert not [module for module in modules if module.split(".")[0] == "scr"]
