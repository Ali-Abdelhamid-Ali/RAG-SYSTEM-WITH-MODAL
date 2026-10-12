"""The courses a student picked for one Raven conversation (M13, T15).

A student chooses study material with chat commands (``/مواد``, ``/مادة 2``,
``/مادتي``, ``/الغاء``; ``scr/integrations/assistant_commands.py``).  What they
chose is conversation state, so it is stored on the conversation's existing
``conversation_state`` row of ``user_memory_facts``, in the nullable
``rag_library_course_selection`` column added by revision
``20261018_course_selection``.  There is no new table.

The stored value is one canonical JSON document:

* ``menu`` -- the numbered list the student was last shown, as
  ``[{"ref", "title"}]``.  Keeping the snapshot is what keeps a number stable:
  ``/مادة 2`` means the second line the student actually read, even if a course
  was published or withdrawn since.
* ``selected`` -- the opaque course keys the conversation answers from.  A key
  is an LMS course key (``lms-course/<sha256>``) when the course is linked to
  one, otherwise a programme course key (``course/<sha256>``); the library
  expands it to every authorized course reference behind it at question time.

Only opaque keys and display titles are stored -- never a question, an answer,
or anything the student typed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

COURSE_SELECTION_FORMAT = "assistant-course-selection-v1"
#: The longest menu a student is shown; a longer catalogue is cut, not paged.
MAX_MENU_COURSES = 40
#: Matches ``NativeLibrarySelection``'s eight-course bound: a key expands to
#: at least one course reference, so more keys could never be validated.
MAX_SELECTED_COURSES = 8
MAX_TITLE_CHARACTERS = 200
MAX_REF_CHARACTERS = 255
#: The column is ``TEXT``; the bounds above keep a document far below it.
MAX_DOCUMENT_BYTES = 32_768


def _ref(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > MAX_REF_CHARACTERS
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ValueError("course selection reference is invalid")
    return value


def display_title(value: object) -> str:
    """One bounded, single-line title, as the menu snapshot stores it."""

    if not isinstance(value, str):
        raise ValueError("course selection title is invalid")
    title = " ".join("".join(" " if ord(char) < 32 or ord(char) == 127 else char for char in value).split())
    if not title:
        raise ValueError("course selection title is invalid")
    return title[:MAX_TITLE_CHARACTERS]


@dataclass(frozen=True, slots=True)
class CourseMenuEntry:
    """One numbered line of the menu the student was shown."""

    ref: str
    title: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "ref", _ref(self.ref))
        object.__setattr__(self, "title", display_title(self.title))


@dataclass(frozen=True, slots=True)
class CourseSelectionState:
    """The menu snapshot and the chosen course keys of one conversation."""

    menu: tuple[CourseMenuEntry, ...] = ()
    selected: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.menu, tuple) or not all(isinstance(item, CourseMenuEntry) for item in self.menu):
            raise ValueError("course selection menu is invalid")
        if len(self.menu) > MAX_MENU_COURSES:
            raise ValueError("course selection menu is too long")
        if len({item.ref for item in self.menu}) != len(self.menu):
            raise ValueError("course selection menu repeats a course")
        if not isinstance(self.selected, tuple):
            raise ValueError("selected courses are invalid")
        selected = tuple(_ref(value) for value in self.selected)
        if len(selected) > MAX_SELECTED_COURSES:
            raise ValueError("too many selected courses")
        if len(set(selected)) != len(selected):
            raise ValueError("selected courses repeat a course")
        object.__setattr__(self, "selected", selected)

    @property
    def empty(self) -> bool:
        return not self.menu and not self.selected

    def title_for(self, ref: str) -> str | None:
        return next((item.title for item in self.menu if item.ref == ref), None)

    @property
    def canonical_json(self) -> str | None:
        """The stored document, or ``None`` (SQL NULL) for an empty state."""

        if self.empty:
            return None
        value = json.dumps(
            {
                "format": COURSE_SELECTION_FORMAT,
                "menu": [{"ref": item.ref, "title": item.title} for item in self.menu],
                "selected": list(self.selected),
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        if len(value.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise ValueError("course selection document is too large")
        return value

    @classmethod
    def from_json(cls, value: str | None) -> "CourseSelectionState":
        """Parse a stored document; ``None`` is the empty state."""

        if value is None:
            return cls()
        if not isinstance(value, str) or len(value.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise ValueError("course selection document is invalid")
        try:
            payload = json.loads(value)
        except (TypeError, ValueError):
            raise ValueError("course selection document is invalid") from None
        if (
            not isinstance(payload, dict)
            or set(payload) != {"format", "menu", "selected"}
            or payload["format"] != COURSE_SELECTION_FORMAT
            or not isinstance(payload["menu"], list)
            or not isinstance(payload["selected"], list)
            or not all(isinstance(item, dict) and set(item) == {"ref", "title"} for item in payload["menu"])
        ):
            raise ValueError("course selection document has an invalid shape")
        state = cls(
            menu=tuple(CourseMenuEntry(item["ref"], item["title"]) for item in payload["menu"]),
            selected=tuple(payload["selected"]),
        )
        if state.canonical_json != value:
            raise ValueError("course selection document is not canonical")
        return state
