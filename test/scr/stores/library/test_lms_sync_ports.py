"""The library's LMS sync requester port: a pure declaration with no first-party import."""

from __future__ import annotations

import ast
from pathlib import Path

import scr.stores.library.lms_sync_ports as lms_sync_ports
from scr.integrations.lms_contract import LmsSyncNotice
from scr.stores.library.lms_sync_ports import LmsSyncRequester


class _Recorder:
    def __init__(self) -> None:
        self.notices: list[LmsSyncNotice] = []

    def request(self, notice: LmsSyncNotice) -> None:
        self.notices.append(notice)


class _NoRequest:
    def submit(self, notice: LmsSyncNotice) -> None:  # pragma: no cover - shape only
        return None


def test_a_structural_requester_satisfies_the_port_and_a_wrong_shape_does_not() -> None:
    assert isinstance(_Recorder(), LmsSyncRequester)
    assert not isinstance(_NoRequest(), LmsSyncRequester)
    requester: LmsSyncRequester[LmsSyncNotice] = _Recorder()
    notice = LmsSyncNotice(doctype="Course Lesson", name="lesson-1", event="update", modified="2026-10-12T10:00:00Z")
    requester.request(notice)
    assert requester.notices == [notice]  # type: ignore[attr-defined]


def test_the_port_imports_nothing_first_party() -> None:
    """Naming ``LmsSyncNotice`` here would add a ``library -> raven`` edge."""

    tree = ast.parse(Path(lms_sync_ports.__file__).read_text(encoding="utf-8"))
    modules = [
        node.module or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
    ] + [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    assert modules, "the scan found no import at all"
    assert not [module for module in modules if module.split(".")[0] == "scr"]
