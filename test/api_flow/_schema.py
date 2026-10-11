"""Read the journey order and the operation set from the *rendered* schema.

api-flow-marker: p15-schema-v1

Never ``app.routes``: FastAPI 0.142 defers ``include_router``, so a shallow
walk of ``app.routes`` sees placeholders whose ``.path`` is ``None`` and an
assertion over it passes on an empty set (CLAUDE.md section 5.4).  Every scan
here reads the schema the running application serves at ``/openapi.json``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

HTTP_METHODS = ("get", "post", "put", "patch", "delete")
UNGROUPED = "(no x-tagGroups entry)"


@dataclass(frozen=True)
class JourneyStep:
    position: int
    group: str
    tag: str
    method: str  # upper case
    path: str

    @property
    def op(self) -> tuple[str, str]:
        return (self.method, self.path)


def operations(schema: dict) -> list[tuple[str, str]]:
    """Every ``(METHOD, path)`` in the rendered schema, in schema order."""

    return [
        (method.upper(), path)
        for path, item in schema.get("paths", {}).items()
        for method in item
        if method in HTTP_METHODS and isinstance(item[method], dict)
    ]


def assert_scan_matched_something(found, *, minimum: int) -> None:
    """Anti-vacuity guard: an empty or shallow scan must fail, not pass."""

    assert len(found) >= minimum, (
        f"the schema scan matched {len(found)} operations, expected at least {minimum}; "
        "an empty scan would make every coverage assertion vacuous"
    )


def journey(schema: dict) -> list[JourneyStep]:
    """The walk-through order: ``x-tagGroups`` group order, then tag order
    inside the group, then the schema's own path order inside a tag.

    An operation whose tag appears in no group is appended after every group
    under ``UNGROUPED`` -- it is still walked, and ``ungrouped`` reports it.
    """

    ordered_ops = operations(schema)
    tag_of: dict[tuple[str, str], str] = {}
    for method, path in ordered_ops:
        tags = schema["paths"][path][method.lower()].get("tags") or ["(untagged)"]
        tag_of[(method, path)] = tags[0]
    steps: list[JourneyStep] = []
    placed: set[tuple[str, str]] = set()
    for group in schema.get("x-tagGroups", []):
        for tag in group["tags"]:
            for op in ordered_ops:
                if op not in placed and tag_of[op] == tag:
                    steps.append(JourneyStep(len(steps), group["name"], tag, op[0], op[1]))
                    placed.add(op)
    for op in ordered_ops:
        if op not in placed:
            steps.append(JourneyStep(len(steps), UNGROUPED, tag_of[op], op[0], op[1]))
            placed.add(op)
    return steps


def ungrouped(schema: dict) -> list[tuple[str, str]]:
    return [step.op for step in journey(schema) if step.group == UNGROUPED]


def group_numbers(schema: dict) -> list[int]:
    numbers = []
    for group in schema.get("x-tagGroups", []):
        head = group["name"].split(" ", 1)[0]
        numbers.append(int(head))
    return numbers


_PARAM = re.compile(r"\{[^}/]+\}")


def template_for(templates, method: str, concrete_path: str) -> str | None:
    """Map a concrete request path to its schema template, most literal first."""

    best: tuple[int, str] | None = None
    for template_method, template in templates:
        if template_method != method:
            continue
        # Schema templates hold only ``[a-z0-9/_-]`` and ``{name}`` segments,
        # so substituting the parameters is the whole translation.
        pattern = "^" + _PARAM.sub("[^/]+", template) + "$"
        if re.match(pattern, concrete_path):
            score = len(_PARAM.findall(template))
            if best is None or score < best[0]:
                best = (score, template)
    return best[1] if best else None
