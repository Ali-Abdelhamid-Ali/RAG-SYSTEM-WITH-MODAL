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

Since M13 T20 a student may also pick single books (``/كتب``, ``/كتب 1 3``).
The document then takes its version-2 shape, which adds:

* ``book_menu`` -- the numbered book list last shown, as
  ``[{"ref", "title", "course"}]`` (resource id, title, course-menu key);
* ``books`` -- the chosen book ids; when non-empty a question answers from
  exactly these books instead of the chosen courses' chapters;
* ``numbers_for`` -- which list a bare number (``2``, ``1 3``) refers to:
  ``"courses"`` or ``"books"``, whichever was shown last.

A state with no book data is still written in the version-1 shape, byte for
byte, so every document stored before T20 keeps reading and re-serialising
identically.

Since 2026-11-05 (owner: every feature on Raven and mobile) a student may
also pick single LMS lessons (``/دروس``, ``/درس 3 5``) and their own uploaded
files (``/ملفاتي``, ``/ملف 2``), as the mobile app does with ``lessons`` and
``files``.  The document then takes its version-3 shape, which adds:

* ``lesson_menu`` / ``file_menu`` -- the numbered lists last shown, as
  ``[{"ref", "title", "course"}]`` (lesson alias or file id, title, and the
  library ``course_ref`` it belongs to);
* ``lessons`` / ``files`` -- the chosen entries in the same shape, so a
  question resolves them without the (trimmable) menus;
* ``numbers_for`` may also be ``"lessons"`` or ``"files"``.

Lessons and files narrow a choice like books do; books and lessons/files
exclude each other.  A state with none of them keeps its v1 or v2 shape.

Only opaque keys and display titles are stored -- never a question, an answer,
or anything the student typed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

COURSE_SELECTION_FORMAT = "assistant-course-selection-v1"
#: M13 T20: the same document with chosen books.
COURSE_SELECTION_FORMAT_V2 = "assistant-course-selection-v2"
#: 2026-11-05: the same document with chosen lessons and own files.
COURSE_SELECTION_FORMAT_V3 = "assistant-course-selection-v3"
#: The longest menu a student is shown; a longer catalogue is cut, not paged.
MAX_MENU_COURSES = 40
#: Matches ``NativeLibrarySelection``'s eight-course bound: a key expands to
#: at least one course reference, so more keys could never be validated.
MAX_SELECTED_COURSES = 8
MAX_TITLE_CHARACTERS = 200
MAX_REF_CHARACTERS = 255
#: M13 T20: the longest book menu, and the most books one choice may hold --
#: each book is one of a native selection's fifty source entries.
MAX_MENU_BOOKS = 50
MAX_SELECTED_BOOKS = 50
#: The column is ``TEXT`` (65,535 bytes on MariaDB).  The bounds above do
#: *not* keep a document below this on their own: a 200-character title is up
#: to 800 UTF-8 bytes (stored with ``ensure_ascii=False``) and a ref up to 255,
#: so the worst case is about 43 KB of course menu (40 x ~1,080), 67 KB of book
#: menu (50 x ~1,345), 2 KB of chosen courses and 13 KB of chosen books --
#: about 125 KB.  :func:`fit_document` is what keeps a stored document within
#: this limit: it trims the menu snapshots, never a choice.  The choices alone
#: (8 + 50 refs of at most 258 bytes each, about 15 KB) always fit.
MAX_DOCUMENT_BYTES = 60_000
#: 2026-11-05: the longest lesson and file menus, and the most of each one
#: choice may hold (the mobile bounds: fifty lessons, twenty files).
MAX_MENU_LESSONS = 50
MAX_SELECTED_LESSONS = 50
MAX_MENU_FILES = 50
MAX_SELECTED_FILES = 20
NUMBERS_FOR = ("courses", "books", "lessons", "files")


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
class BookMenuEntry:
    """One numbered line of the book menu the student was shown (M13 T20)."""

    ref: str
    title: str
    course: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "ref", _ref(self.ref))
        object.__setattr__(self, "title", display_title(self.title))
        object.__setattr__(self, "course", _ref(self.course))


@dataclass(frozen=True, slots=True)
class ScopedEntry:
    """A lesson or own file, with the library ``course_ref`` it belongs to (2026-11-05)."""

    ref: str
    title: str
    course: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "ref", _ref(self.ref))
        object.__setattr__(self, "title", display_title(self.title))
        object.__setattr__(self, "course", _ref(self.course))

    def as_json(self) -> dict[str, str]:
        return {"course": self.course, "ref": self.ref, "title": self.title}


def _scoped(items: object, *, limit: int, name: str) -> tuple[ScopedEntry, ...]:
    if not isinstance(items, tuple) or not all(isinstance(item, ScopedEntry) for item in items):
        raise ValueError(f"{name} is invalid")
    if len(items) > limit:
        raise ValueError(f"{name} is too long")
    if len({item.ref for item in items}) != len(items):
        raise ValueError(f"{name} repeats an entry")
    return items


@dataclass(frozen=True, slots=True)
class CourseSelectionState:
    """The menu snapshots and the chosen course keys and books of one conversation."""

    menu: tuple[CourseMenuEntry, ...] = ()
    selected: tuple[str, ...] = ()
    book_menu: tuple[BookMenuEntry, ...] = ()
    books: tuple[str, ...] = ()
    numbers_for: str = "courses"
    lesson_menu: tuple[ScopedEntry, ...] = ()
    lessons: tuple[ScopedEntry, ...] = ()
    file_menu: tuple[ScopedEntry, ...] = ()
    files: tuple[ScopedEntry, ...] = ()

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
        if not isinstance(self.book_menu, tuple) or not all(isinstance(item, BookMenuEntry) for item in self.book_menu):
            raise ValueError("book menu is invalid")
        if len(self.book_menu) > MAX_MENU_BOOKS:
            raise ValueError("book menu is too long")
        if len({item.ref for item in self.book_menu}) != len(self.book_menu):
            raise ValueError("book menu repeats a book")
        if not isinstance(self.books, tuple):
            raise ValueError("selected books are invalid")
        books = tuple(_ref(value) for value in self.books)
        if len(books) > MAX_SELECTED_BOOKS:
            raise ValueError("too many selected books")
        if len(set(books)) != len(books):
            raise ValueError("selected books repeat a book")
        object.__setattr__(self, "books", books)
        if self.numbers_for not in NUMBERS_FOR:
            raise ValueError("course selection numbers target is invalid")
        _scoped(self.lesson_menu, limit=MAX_MENU_LESSONS, name="lesson menu")
        _scoped(self.lessons, limit=MAX_SELECTED_LESSONS, name="selected lessons")
        _scoped(self.file_menu, limit=MAX_MENU_FILES, name="file menu")
        _scoped(self.files, limit=MAX_SELECTED_FILES, name="selected files")
        if self.books and (self.lessons or self.files):
            raise ValueError("books and lessons or files cannot be chosen together")

    @property
    def empty(self) -> bool:
        return not self.menu and not self.selected and not self.has_book_data and not self.has_lesson_or_file_data

    @property
    def has_lesson_or_file_data(self) -> bool:
        """Anything only the version-3 shape can hold (2026-11-05)."""

        return bool(
            self.lesson_menu or self.lessons or self.file_menu or self.files
            or self.numbers_for in {"lessons", "files"}
        )

    @property
    def has_book_data(self) -> bool:
        """Anything only the version-2 shape can hold."""

        return bool(self.book_menu or self.books or self.numbers_for == "books")

    @property
    def has_menu(self) -> bool:
        """Some numbered list was shown, so a bare number may be a choice."""

        return bool({
            "books": self.book_menu, "lessons": self.lesson_menu, "files": self.file_menu,
        }.get(self.numbers_for, self.menu))

    def title_for(self, ref: str) -> str | None:
        return next((item.title for item in self.menu if item.ref == ref), None)

    def book_title_for(self, ref: str) -> str | None:
        return next((item.title for item in self.book_menu if item.ref == ref), None)

    @property
    def canonical_json(self) -> str | None:
        """The stored document, or ``None`` (SQL NULL) for an empty state."""

        value = self._document()
        if value is not None and len(value.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise ValueError("course selection document is too large")
        return value

    @property
    def fits(self) -> bool:
        """Whether :attr:`canonical_json` is within ``MAX_DOCUMENT_BYTES``."""

        value = self._document()
        return value is None or len(value.encode("utf-8")) <= MAX_DOCUMENT_BYTES

    def _document(self) -> str | None:
        if self.empty:
            return None
        payload: dict[str, object] = {
            "format": COURSE_SELECTION_FORMAT,
            "menu": [{"ref": item.ref, "title": item.title} for item in self.menu],
            "selected": list(self.selected),
        }
        if self.has_book_data or self.has_lesson_or_file_data:
            payload.update({
                "format": COURSE_SELECTION_FORMAT_V2,
                "book_menu": [
                    {"course": item.course, "ref": item.ref, "title": item.title} for item in self.book_menu
                ],
                "books": list(self.books),
                "numbers_for": self.numbers_for,
            })
        if self.has_lesson_or_file_data:
            payload.update({
                "format": COURSE_SELECTION_FORMAT_V3,
                "lesson_menu": [item.as_json() for item in self.lesson_menu],
                "lessons": [item.as_json() for item in self.lessons],
                "file_menu": [item.as_json() for item in self.file_menu],
                "files": [item.as_json() for item in self.files],
            })
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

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
        v1_keys = {"format", "menu", "selected"}
        v2_keys = v1_keys | {"book_menu", "books", "numbers_for"}
        v3_keys = v2_keys | {"lesson_menu", "lessons", "file_menu", "files"}
        scoped = ("lesson_menu", "lessons", "file_menu", "files")
        if (
            not isinstance(payload, dict)
            or (payload.get("format"), set(payload)) not in (
                (COURSE_SELECTION_FORMAT, v1_keys), (COURSE_SELECTION_FORMAT_V2, v2_keys),
                (COURSE_SELECTION_FORMAT_V3, v3_keys),
            )
            or not all(
                isinstance(payload.get(name, []), list)
                and all(isinstance(item, dict) and set(item) == {"course", "ref", "title"} for item in payload.get(name, []))
                for name in scoped
            )
            or not isinstance(payload["menu"], list)
            or not isinstance(payload["selected"], list)
            or not all(isinstance(item, dict) and set(item) == {"ref", "title"} for item in payload["menu"])
            or not isinstance(payload.get("book_menu", []), list)
            or not isinstance(payload.get("books", []), list)
            or not all(
                isinstance(item, dict) and set(item) == {"course", "ref", "title"}
                for item in payload.get("book_menu", [])
            )
        ):
            raise ValueError("course selection document has an invalid shape")
        state = cls(
            menu=tuple(CourseMenuEntry(item["ref"], item["title"]) for item in payload["menu"]),
            selected=tuple(payload["selected"]),
            book_menu=tuple(
                BookMenuEntry(item["ref"], item["title"], item["course"]) for item in payload.get("book_menu", [])
            ),
            books=tuple(payload.get("books", [])),
            numbers_for=payload.get("numbers_for", "courses"),
            **{
                name: tuple(ScopedEntry(item["ref"], item["title"], item["course"]) for item in payload.get(name, []))
                for name in scoped
            },
        )
        if state.canonical_json != value:
            raise ValueError("course selection document is not canonical")
        return state


def fit_document(state: CourseSelectionState) -> CourseSelectionState:
    """``state``, with its menu snapshots trimmed until the document fits.

    The list a bare number refers to now (``numbers_for``) is the one the
    student reads; the other is a stale snapshot, so it goes first, whole.
    Then the current list loses lines from its end -- the caller renders the
    list from the returned state, so the numbers shown always match the
    numbers stored.  The choices (``selected``, ``books``) are never trimmed;
    on their own they always fit.  A state that already fits is returned as
    the same object.
    """

    if state.fits:
        return state
    menus = {"courses": "menu", "books": "book_menu", "lessons": "lesson_menu", "files": "file_menu"}
    field = menus[state.numbers_for]
    # Every stale snapshot goes first, whole; then the current list's tail.
    state = replace(state, **{name: () for name in menus.values() if name != field})
    while not state.fits and getattr(state, field):
        state = replace(state, **{field: getattr(state, field)[:-1]})
    if not state.fits:
        raise ValueError("course selection choices are too large")
    return state

