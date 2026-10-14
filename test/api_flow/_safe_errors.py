"""Bounded exception metadata for the synthetic journey; no exception text."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).absolute().parents[2]
MAX_NODES, MAX_DEPTH, MAX_EDGES = 12, 8, 24
MAX_FRAMES, MAX_FRAME_SCAN, MAX_OUTPUT_BYTES = 3, 64, 16_384
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
_FILE = re.compile(r"(?:scr|test|tools|bridge)/[A-Za-z0-9_./-]{1,150}\.py\Z")


def diagnostic(error: BaseException) -> str:
    """Return a complete JSON value. Bounds are explicit, never a string slice."""
    if isinstance(error, WorkerFailure):
        return error.safe_diagnostic
    result = {"schema": "safe-exception/1", "nodes": [], "truncated": False, "cycles": 0, "shared": 0}
    seen: dict[int, int] = {}
    active: set[int] = set()
    edge_count = 0

    def visit(exc: BaseException, depth: int) -> int | None:
        nonlocal edge_count
        identity = id(exc)
        if identity in seen:
            result["cycles" if identity in active else "shared"] += 1
            return seen[identity]
        if depth > MAX_DEPTH or len(seen) >= MAX_NODES:
            result["truncated"] = True
            return None
        index = seen[identity] = len(seen)
        active.add(identity)
        name = type(exc).__name__
        node = {"type": name if _NAME.fullmatch(name) else "UnknownError", "frames": [], "edges": []}
        result["nodes"].append(node)
        args = BaseException.args.__get__(exc)
        if args and type(args[0]) is int and -(2 ** 31) <= args[0] < 2 ** 31:
            node["errno"] = args[0]
        tb = BaseException.__traceback__.__get__(exc)
        scanned = 0
        while tb is not None and scanned < MAX_FRAME_SCAN:
            scanned += 1
            # Code metadata only: no traceback.extract_tb/linecache/source/locals.
            code = tb.tb_frame.f_code
            filename = Path(os.path.abspath(code.co_filename))
            if filename.is_relative_to(ROOT):
                relative = filename.relative_to(ROOT).as_posix()
                function = code.co_name
                if (_FILE.fullmatch(relative) and not {".", ".."}.intersection(relative.split("/"))
                        and (_NAME.fullmatch(function) or function in {"<module>", "<lambda>"})
                        and 0 < tb.tb_lineno < 10_000_000):
                    node["frames"].append({"file": relative, "function": function, "line": tb.tb_lineno})
                    if len(node["frames"]) > MAX_FRAMES:
                        del node["frames"][0]
                        result["truncated"] = True
            tb = tb.tb_next
        if tb is not None:
            result["truncated"] = True

        def link(kind: str, child: object) -> None:
            nonlocal edge_count
            if not isinstance(child, BaseException):
                return
            if edge_count >= MAX_EDGES:
                result["truncated"] = True
                return
            edge_count += 1
            target = visit(child, depth + 1)
            if target is not None:
                node["edges"].append({"kind": kind, "node": target})

        link("cause", BaseException.__cause__.__get__(exc))
        # SQLAlchemy stores orig here. Do not evaluate arbitrary properties.
        link("orig", exc.__dict__.get("orig"))
        if isinstance(exc, BaseExceptionGroup):
            children = BaseExceptionGroup.exceptions.__get__(exc)
            if len(children) > MAX_EDGES:
                result["truncated"] = True
            for child in children[:MAX_EDGES]:
                link("group", child)
        active.remove(identity)
        return index

    visit(error, 0)
    encoded = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if len(encoded.encode("ascii")) > MAX_OUTPUT_BYTES:
        # Preserve every admitted leaf type/errno if metadata reaches the cap.
        result["truncated"] = True
        for node in result["nodes"]:
            node["frames"], node["edges"] = [], []
        encoded = json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return encoded


class WorkerFailure(AssertionError):
    """Carry only the projection, so pytest never receives the raw worker cause."""

    def __init__(self, worker: str, error: BaseException) -> None:
        if worker not in {"answer", "library"}:
            raise ValueError("unknown worker kind")
        self.safe_diagnostic = diagnostic(error)
        super().__init__(f"{worker} worker stopped; safe_exception={self.safe_diagnostic}")
