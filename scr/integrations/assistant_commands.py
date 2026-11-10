"""Chat commands a student uses to pick the courses the assistant answers from.

M13, T15 (``LMS_LIBRARY_PLAN.md`` §4.2).  In the no-patch MVP the Raven bridge
sends no library selection, so a student chooses material in the DM itself:

========================  =================================================
``/مواد`` · ``/courses``   numbered list of the courses they may pick
``/مادة 2`` · ``/course 2`` choose course 2 of that list (``/مادة 1 3``: two)
``2`` · ``1 3``            the same, as bare numbers, once a list was shown
``/مادتي`` · ``/mycourses`` the courses (and books) chosen now
``/الغاء`` · ``/عام`` · ``/clear`` choose none (plain chat again; ``/عام`` 2026-11-10)
``/مساعدة`` · ``/help``      the command index, Arabic or English (2026-11-10)
``/كتب`` · ``/books``       numbered list of the books of the chosen courses
                           (of every offered course when none is chosen)
``/كتب 1 3 4``             answer from exactly those books (at most 50)
``/دروس`` · ``/lessons``     numbered lessons (with material) of the chosen courses
``/درس 3 5`` · ``/lesson``   answer from exactly those lessons (at most 50)
``/ملفاتي`` · ``/myfiles``   numbered list of the student's own files, with status
``/ملف 2`` · ``/file 2``     answer from exactly those own files (ready only)
``/امسح 2`` · ``/deletefile`` delete own file 2 of that list
========================  =================================================
Lessons and own files (2026-11-05, owner: every feature on Raven and on
mobile) are the Raven form of the mobile ``lessons`` and ``files``; they come
from the same library reads (``list_course_lessons``, the private-file page).

Books (M13 T20) narrow a choice: once books are chosen a question answers
from those books only, not from the courses' chapters.  Choosing courses
again (``/مادة``) drops the chosen books -- "every book of the course".
Bare numbers refer to whichever list was shown last.

A command is answered by the dispatcher before any retrieval, with a fixed
Arabic reply and no model call, on the same deterministic delivery path as a
clarification (``answer_reason="assistant_command"``).  It is not a question:
it is never counted, summarized, titled or fed back into a later prompt.

This module is pure: parsing, the reply templates (all of them, here) and the
state transition.  It reads no database and calls no service; the dispatcher
hands it the stored :class:`CourseSelectionState` and the courses the library
offers now, and stores what it returns.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from scr.DB.schemas.course_selection import (
    MAX_MENU_BOOKS,
    MAX_MENU_COURSES,
    MAX_SELECTED_BOOKS,
    MAX_SELECTED_COURSES,
    BookMenuEntry,
    CourseMenuEntry,
    CourseSelectionState,
    MAX_MENU_FILES,
    MAX_MENU_LESSONS,
    MAX_SELECTED_FILES,
    MAX_SELECTED_LESSONS,
    ScopedEntry,
    display_title,
    fit_document,
)

ASSISTANT_COMMAND_ANSWER_REASON = "assistant_command"
#: The bounds of one native selection (``NativeLibrarySelection``): eight
#: courses, fifty chapter entries.  A choice past them is refused when made.
MAX_SELECTED_COURSE_REFS = 8
MAX_SELECTED_CHAPTERS = 50
#: A course number is at most two digits; a list is at most eight numbers.
_MAX_NUMBER = 99

CommandKind = Literal[
    "list", "select", "show", "clear", "books", "book_select",
    "lessons", "lesson_select", "files", "file_select", "file_delete", "help",
]
#: The 2026-11-05 commands that read lessons or own files.
MATERIAL_COMMAND_KINDS = frozenset({"lessons", "lesson_select", "files", "file_select", "file_delete"})


@dataclass(frozen=True, slots=True)
class AssistantCommand:
    """One parsed command.  ``bare`` marks numbers sent without ``/مادة``."""

    kind: CommandKind
    numbers: tuple[int, ...] = ()
    bare: bool = False
    #: ``/help`` and ``/commands`` (2026-11-10): the index in English; the
    #: Arabic words give it in Arabic.  Read from the command word's script.
    english: bool = False


class OfferedCourse(Protocol):
    """What the library offers now (``scr.stores.library.management.SelectableCourse``)."""

    ref: str
    title: str
    course_refs: tuple[str, ...]
    chapter_count: int


class OfferedBook(Protocol):
    """A book the library offers now (``scr.stores.library.management.SelectableBook``)."""

    ref: str
    title: str
    course_key: str
    course_title: str


@dataclass(frozen=True, slots=True)
class AssistantTurn:
    """The fixed reply, and the state to store with it (``None``: unchanged)."""

    text: str
    state: CourseSelectionState | None = None
    clear_library_binding: bool = False
    #: ``/امسح`` (2026-11-05): the own file the dispatcher deletes before it
    #: stores this reply; ``None`` for every other command.
    delete_file: str | None = None


@dataclass(frozen=True, slots=True)
class LessonLine:
    """One lesson with material of a chosen course, as ``/دروس`` lists it."""

    ref: str       # the library lesson alias (``lms:lesson:...``)
    title: str     # "<chapter> — <lesson>"
    course: str    # the library course_ref it belongs to


@dataclass(frozen=True, slots=True)
class OwnFileLine:
    """One of the student's own files in a chosen course, as ``/ملفاتي`` lists it."""

    ref: str       # the private resource id
    title: str     # the file name
    course: str    # the library course_ref it belongs to
    state: str     # ``core._private_resource_state``


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_LETTERS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ـ": None})
# Bidirectional and zero-width marks a phone keyboard inserts around digits.
_INVISIBLE = dict.fromkeys(
    (0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x061C, 0xFEFF, *range(0x202A, 0x202F), *range(0x2066, 0x206A))
)
_SEPARATORS = r"[\s,،;؛]+"
_NUMBER_LIST = re.compile(rf"\d{{1,2}}(?:{_SEPARATORS}\d{{1,2}})*")
_COMMAND = re.compile(r"/\s*([^\s\d]+)\s*(.*)")
_WORDS: dict[str, CommandKind] = {
    "مواد": "list", "المواد": "list", "courses": "list",
    "ماده": "select", "مادة": "select", "course": "select",
    "مادتي": "show", "موادي": "show", "mycourses": "show",
    "الغاء": "clear", "عام": "clear", "general": "clear", "clear": "clear",
    "كتب": "books", "الكتب": "books", "books": "books",
    "دروس": "lessons", "الدروس": "lessons", "lessons": "lessons",
    "درس": "lesson_select", "الدرس": "lesson_select", "lesson": "lesson_select",
    "ملفاتي": "files", "myfiles": "files", "files": "files",
    "ملف": "file_select", "file": "file_select",
    "امسح": "file_delete", "امسح_ملف": "file_delete", "مسح": "file_delete", "deletefile": "file_delete",
    "مساعدة": "help", "مساعده": "help", "اوامر": "help", "الاوامر": "help", "help": "help", "commands": "help",
}


def normalize_command_text(text: str) -> str:
    """Fold the spellings a student may type into one comparable form.

    NFKC (full-width ``／`` and digits), Arabic-Indic and Persian digits to
    ASCII, the hamza/alef and ``ى`` variants and tatweel, invisible
    direction marks removed, case folded, whitespace collapsed.
    """

    folded = unicodedata.normalize("NFKC", text).translate(_INVISIBLE).translate(_DIGITS).translate(_LETTERS)
    return " ".join(folded.casefold().split())


def _numbers(text: str, *, limit: int = MAX_SELECTED_COURSES) -> tuple[int, ...] | None:
    if not _NUMBER_LIST.fullmatch(text):
        return None
    values = tuple(dict.fromkeys(int(value) for value in re.split(_SEPARATORS, text) if value))
    return values if len(values) <= limit else None


def parse_assistant_command(text: str) -> AssistantCommand | None:
    """Return the command ``text`` is, or ``None`` for an ordinary question.

    Only the closed command words count; any other ``/word`` is a question.
    A message of bare numbers is a *candidate* selection (``bare=True``): it
    is a command only once the conversation has a menu, which the caller
    checks.  ``/مادة`` with no or malformed numbers is a ``select`` with no
    numbers, answered with the usage line.
    """

    if not isinstance(text, str):
        return None
    normalized = normalize_command_text(text)
    if not normalized:
        return None
    match = _COMMAND.fullmatch(normalized)
    if match is None:
        # Bare numbers may refer to the book list (up to fifty); the course
        # bound (eight) is applied when they turn out to mean courses.
        numbers = _numbers(normalized, limit=MAX_SELECTED_BOOKS)
        return AssistantCommand("select", numbers, bare=True) if numbers else None
    kind = _WORDS.get(match.group(1))
    if kind is None:
        return None
    rest = match.group(2).strip()
    if kind == "help":
        return AssistantCommand("help", english=match.group(1).isascii()) if not rest else None
    if kind == "books":
        # ``/كتب`` lists; ``/كتب 1 3 4`` chooses (malformed numbers: usage).
        if not rest:
            return AssistantCommand("books")
        return AssistantCommand("book_select", _numbers(rest, limit=MAX_SELECTED_BOOKS) or ())
    if kind in {"lessons", "files"}:
        return AssistantCommand(kind) if not rest else None
    if kind in {"lesson_select", "file_select", "file_delete"}:
        limit = MAX_SELECTED_FILES if kind == "file_select" else 1 if kind == "file_delete" else MAX_SELECTED_LESSONS
        return AssistantCommand(kind, (_numbers(rest, limit=limit) or ()) if rest else ())
    if kind != "select":
        return AssistantCommand(kind) if not rest else None
    return AssistantCommand("select", (_numbers(rest) or ()) if rest else ())


# ---------------------------------------------------------------------------
# Reply templates (the only place student-facing command text lives)
# ---------------------------------------------------------------------------

LIBRARY_UNAVAILABLE = "اختيار المواد مش متاح دلوقتي. جرّب تاني بعد شوية."
_NO_COURSES = "مفيش مواد متاحة ليك دلوقتي: لسه مفيش محتوى منشور للمواد اللي إنت مسجّل فيها."
_LIST_HEADER = "المواد المتاحة ليك:"
_LIST_FOOTER = (
    "ابعت رقم المادة (مثلًا 1) أو أكتر من رقم (مثلًا 1 3) عشان أجاوبك منها، أو /عام عشان أجاوبك من غير مادة."
    " وكل الأوامر في /مساعدة."
)
#: The command index (owner, 2026-11-10): every command in its Arabic and
#: English spelling, one line each.  A menu, like the course list: fixed text
#: is allowed for it (no model call, no answer to a question).
HELP_INDEX: dict[str, str] = {
    "ar": "\n".join((
        "الأوامر المتاحة (تكتبها بالعربي أو بالإنجليزي):",
        "• /مواد · /courses: المواد اللي تقدر تختار منها، بأرقامها",
        "• /مادة 2 · /course 2: أجاوبك من المادة رقم 2 (أو أكتر من مادة: /مادة 1 3)",
        "• /مادتي · /mycourses: المواد والكتب المختارة دلوقتي",
        "• /كتب · /books: كتب المواد المختارة، و/كتب 1 3 عشان أجاوبك من كتب بعينها",
        "• /دروس · /lessons: دروس المادة المختارة، و/درس 3 · /lesson 3 عشان أجاوبك من دروس بعينها",
        "• /ملفاتي · /myfiles: ملفاتك الخاصة وحالتها، و/ملف 2 · /file 2 عشان أجاوبك من ملف بعينه",
        "• /امسح 2 · /deletefile 2: يمسح ملفك رقم 2 من /ملفاتي",
        "• /عام · /general (أو /الغاء · /clear): أجاوبك من غير مادة",
        "• /مساعدة · /help: القايمة دي",
        "وتقدر تبعت صورة لوحدها أو مع سؤالك، أو ملف PDF أو Word أو PowerPoint أو نص يتضاف لمكتبتك الخاصة.",
    )),
    "en": "\n".join((
        "Commands (you can type them in Arabic or English):",
        "• /courses · /مواد: the courses you can choose, numbered",
        "• /course 2 · /مادة 2: answer from course 2 (or several: /course 1 3)",
        "• /mycourses · /مادتي: the courses and books chosen now",
        "• /books · /كتب: the books of the chosen courses; /books 1 3 answers from those books",
        "• /lessons · /دروس: the lessons of the chosen course; /lesson 3 · /درس 3 answers from those lessons",
        "• /myfiles · /ملفاتي: your own files and their status; /file 2 · /ملف 2 answers from that file",
        "• /deletefile 2 · /امسح 2: deletes your file 2 of /myfiles",
        "• /general · /عام (or /clear · /الغاء): answer with no material",
        "• /help · /مساعدة: this list",
        "You can also send an image alone or with your question, or a PDF, Word, PowerPoint or text file to add to your own library.",
    )),
}
_LIST_CHOSEN_MARK = "  ✓"
_NEED_MENU = "ابعت /مواد الأول عشان تشوف المواد المتاحة وأرقامها."
_USAGE = "اكتب /مادة ورقم المادة من القايمة، مثلًا: /مادة 2 أو /مادة 1 3"
_OUT_OF_RANGE = "مفيش مادة برقم {numbers} في القايمة. ابعت /مواد عشان تشوف الأرقام."
_GONE = "المادة «{title}» مبقتش متاحة ليك. ابعت /مواد عشان تشوف القايمة الجديدة."
_TOO_MANY = (
    "المواد دي كتير على سؤال واحد (الحد {courses} مواد و{chapters} جزء). اختار مواد أقل."
)
_CHOSEN = "تمام، هجاوبك من:"
_ASK = "ابعت سؤالك."
_SHOW_NONE = "مفيش مادة مختارة دلوقتي، فبجاوبك من غير مادة محددة. ابعت /مواد عشان تختار."
_SHOW = "المواد المختارة دلوقتي:"
_CLEARED = "اتلغى اختيار المواد، وهجاوبك من غير مادة محددة. تقدر تختار تاني بـ /مواد."
_CLEARED_NOTHING = "مفيش مادة مختارة أصلًا. ابعت /مواد عشان تختار."
_DROPPED = "المادة «{title}» مبقتش ضمن موادك المتاحة، فشلتها من اختيارك."
_DROPPED_ALL = "دلوقتي مفيش مادة مختارة، فهجاوبك من غير مادة محددة."
_RESEND = "ابعت سؤالك تاني."
_SELECTION_TOO_LARGE = "المواد المختارة كبيرة على سؤال واحد. اختار مواد أقل بـ /مادة، وبعدين ابعت سؤالك تاني."
# M13 T20: books.
_NO_BOOKS = "مفيش كتب منشورة في المواد دي لسه."
_BOOKS_HEADER = "الكتب المتاحة:"
_BOOKS_FOOTER = "ابعت رقم الكتاب (مثلًا 1) أو أكتر من رقم (مثلًا /كتب 1 3 4) عشان أجاوبك من الكتب دي بس."
_NEED_BOOK_MENU = "ابعت /كتب الأول عشان تشوف الكتب المتاحة وأرقامها."
_BOOK_USAGE = "اكتب /كتب وأرقام الكتب من القايمة، مثلًا: /كتب 1 3 4"
_BOOK_OUT_OF_RANGE = "مفيش كتاب برقم {numbers} في القايمة. ابعت /كتب عشان تشوف الأرقام."
_BOOK_GONE = "الكتاب «{title}» مبقاش متاح ليك. ابعت /كتب عشان تشوف القايمة الجديدة."
_BOOKS_TOO_MANY = "الكتب دي من مواد كتير على سؤال واحد (الحد {courses} مواد و{books} كتاب). اختار كتب أقل."
_BOOKS_CHOSEN = "تمام، هجاوبك من الكتب دي بس:"
_SHOW_BOOKS = "الكتب المختارة دلوقتي:"
_BOOK_DROPPED = "الكتاب «{title}» مبقاش متاح، فشلته من اختيارك."
# 2026-11-05: lessons and own files.
_NEED_COURSE_FOR_LESSONS = "اختار مادة الأول بـ /مواد، وبعدين ابعت /دروس عشان تشوف دروسها."
_NEED_COURSE_FOR_FILES = "اختار مادة الأول بـ /مواد، وبعدين ابعت /ملفاتي عشان تشوف ملفاتك فيها."
_NO_LESSONS = "مفيش دروس فيها محتوى في المادة المختارة لسه."
_LESSONS_HEADER = "دروس المادة:"
_LESSONS_FOOTER = "ابعت /درس ورقم الدرس (مثلًا /درس 3) أو أكتر من رقم (مثلًا /درس 1 4) عشان أجاوبك من الدروس دي بس."
_NEED_LESSON_MENU = "ابعت /دروس الأول عشان تشوف الدروس وأرقامها."
_LESSON_USAGE = "اكتب /درس وأرقام الدروس من القايمة، مثلًا: /درس 3 أو /درس 1 4"
_LESSON_OUT_OF_RANGE = "مفيش درس برقم {numbers} في القايمة. ابعت /دروس عشان تشوف الأرقام."
_LESSONS_CHOSEN = "تمام، هجاوبك من الدروس دي بس:"
_NO_FILES = (
    "مفيش ملفات ليك في المادة المختارة. ابعتلي هنا أي ملف PDF أو Word أو PowerPoint أو نص "
    "وأنا أضيفه لمكتبتك الخاصة."
)
_FILES_HEADER = "ملفاتك في المادة:"
_FILES_FOOTER = "ابعت /ملف ورقم الملف عشان أجاوبك منه بس، أو /امسح ورقم الملف عشان تمسحه."
_NEED_FILE_MENU = "ابعت /ملفاتي الأول عشان تشوف ملفاتك وأرقامها."
_FILE_USAGE = "اكتب /ملف وأرقام الملفات من القايمة، مثلًا: /ملف 2 أو /ملف 1 3"
_FILE_OUT_OF_RANGE = "مفيش ملف برقم {numbers} في القايمة. ابعت /ملفاتي عشان تشوف الأرقام."
_FILE_NOT_READY = "الملف «{title}» مش جاهز ({status})، فمش هقدر أجاوب منه دلوقتي."
_FILE_GONE = "الملف «{title}» مبقاش موجود. ابعت /ملفاتي عشان تشوف القايمة الجديدة."
_FILES_CHOSEN = "تمام، هجاوبك من الملفات دي بس:"
_DELETE_USAGE = "اكتب /امسح ورقم ملف واحد من /ملفاتي، مثلًا: /امسح 2"
_FILE_DELETED = "اتمسح الملف «{title}» من مكتبتك."
_SHOW_LESSONS = "الدروس المختارة دلوقتي:"
_SHOW_FILES = "ملفاتك المختارة دلوقتي:"
#: A question whose chosen lessons or files no longer resolve (withdrawn
#: lesson, deleted or failed file): never answered from more than was chosen.
MATERIAL_UNRESOLVED = (
    "الدروس أو الملفات اللي اخترتها مبقتش متاحة كلها. ابعت /دروس أو /ملفاتي واختار من جديد، "
    "أو /مادة عشان أجاوبك من المادة كلها."
)
#: The student-facing status of an own file (``core._private_resource_state``).
_FILE_STATUS = {
    "active": "✅ جاهز", "pending": "⏳ بيتجهز", "processing": "⏳ بيتجهز",
    "failed": "❌ اترفض", "deletion_pending": "🗑️ بيتمسح", "deleted": "🗑️ بيتمسح",
}

#: An image sent before any course was chosen: images are read only inside a
#: chosen course, so the student is told instead of the image being dropped.
IMAGE_NEEDS_COURSE = "عشان أقرا الصورة لازم تختار مادة الأول: ابعت /مواد واختار رقم المادة، وبعدين ابعت الصورة تاني."
#: A question that points at an image when none came with it (2026-11-05):
#: answered here, never by the model, which invented a finding.
IMAGE_NOT_ATTACHED = {
    "ar": "مفيش صورة وصلتني مع السؤال ده. ابعت الصورة مع السؤال في نفس الرسالة وأنا أقراها.",
    "en": "No image reached me with this question. Send the image together with the question in the same message.",
}
#: A question about the chosen material itself (a lesson, a file, the course)
#: that no excerpt of that material answers (2026-11-05, plan C1): said
#: plainly instead of answering from general knowledge, which invented the
#: content of a lesson or a file.
MATERIAL_NOT_FOUND = {
    "ar": "مالقيتش إجابة للسؤال ده في المادة اللي اخترتها. جرّب تسأل بكلمات من الدرس أو الملف نفسه، "
          "أو اختار مادة تانية بـ /مواد.",
    "en": "I could not find this in the material you chose. Try asking with words from the lesson or file "
          "itself, or choose other material with /مواد.",
}
#: A question whose chosen courses were not withdrawn and are within bounds,
#: but which acceptance still could not scope (for example the library was
#: briefly unavailable to the API).  Never answered from no course instead.
SELECTION_UNRESOLVED = (
    "مقدرتش أجهّز المواد اللي اخترتها للرسالة دي. ابعتها تاني بعد شوية، "
    "ولو المشكلة فضلت ابعت /مواد واختار من جديد."
)


def _bullets(titles: Sequence[str]) -> str:
    return "\n".join(f"• {title}" for title in titles)


def _join(*parts: str) -> str:
    return "\n\n".join(part for part in parts if part)


def _numbers_text(numbers: Sequence[int]) -> str:
    return "، ".join(str(number) for number in numbers)


# ---------------------------------------------------------------------------
# State transitions
# ---------------------------------------------------------------------------


def _prune(state: CourseSelectionState, offered: dict[str, OfferedCourse]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    kept = tuple(ref for ref in state.selected if ref in offered)
    dropped = tuple(ref for ref in state.selected if ref not in offered)
    return kept, dropped


def untitled_course_refs(state: CourseSelectionState) -> tuple[str, ...]:
    """Chosen courses the stored menu snapshot cannot name.

    A course chosen by the LMS button (``preselect_course``, T16) was never
    listed in this conversation, so its title is not in the menu.  The
    dispatcher reads these titles from the library
    (``course_menu_titles``) and passes them as ``known_titles``; without
    them a withdrawn course is named only «مادة» (T17 §9-ز).
    """

    return tuple(ref for ref in state.selected if state.title_for(ref) is None)


def _course_name(state: CourseSelectionState, ref: str, known_titles: Mapping[str, str] | None) -> str:
    """A chosen course's title: the menu snapshot, else the library's, else «مادة»."""

    stored = state.title_for(ref)
    if stored:
        return stored
    known = (known_titles or {}).get(ref)
    if isinstance(known, str) and known.strip():
        return display_title(known)
    return "مادة"


def _title(
    state: CourseSelectionState, ref: str, offered: dict[str, OfferedCourse], known_titles: Mapping[str, str] | None,
) -> str:
    if ref in offered:
        return display_title(offered[ref].title)
    return _course_name(state, ref, known_titles)


def _dropped_lines(
    state: CourseSelectionState, dropped: Sequence[str], known_titles: Mapping[str, str] | None = None,
) -> str:
    return "\n".join(_DROPPED.format(title=_course_name(state, ref, known_titles)) for ref in dropped)


def _has_material(state: CourseSelectionState) -> bool:
    return bool(state.selected or state.books or state.lessons or state.files)


def _transition(state: CourseSelectionState, *, menu=None, selected: tuple[str, ...], **changes) -> tuple[CourseSelectionState, bool]:
    """The next state, and whether the conversation's material binding ends.

    Leaving every course and book releases the binding, so the next question
    may be plain chat; changing from one choice to another keeps it, and the
    next question opens a new material epoch through the scope digest.
    """

    new = fit_document(replace(state, menu=state.menu if menu is None else menu, selected=selected, **changes))
    return new, _has_material(state) and not _has_material(new)


def book_scope(state: CourseSelectionState, offered: Sequence[OfferedCourse]) -> tuple[str, ...]:
    """The course-menu keys whose books ``/كتب`` lists (M13 T20).

    The chosen courses that are still offered, or every offered course when
    none is chosen.  The dispatcher asks the library for the books of
    exactly these keys and hands them to :func:`execute_assistant_command`.
    """

    available = {course.ref for course in offered}
    kept = tuple(ref for ref in state.selected if ref in available)
    return kept or tuple(course.ref for course in offered)


def needs_books(command: AssistantCommand, state: CourseSelectionState) -> bool:
    """Whether answering ``command`` reads the offered books.

    When it does, the dispatcher also reads which chosen books are still
    available (:func:`book_refs_to_check`), without the menu's cut.
    """

    return command.kind in {"books", "book_select", "show"} or (
        command.kind == "select" and command.bare and state.numbers_for == "books"
    ) or (command.kind == "list" and bool(state.books))


def book_refs_to_check(state: CourseSelectionState) -> tuple[str, ...]:
    """The books whose availability a book command needs, beyond the menu.

    The chosen books and every line of the last book menu.  Whether one of
    them is still available is read without the fifty-line cut of the menu
    (a newly published book must not push a chosen one out of the choice).
    """

    return tuple(dict.fromkeys((*state.books, *(entry.ref for entry in state.book_menu))))


def _book_lines(state: CourseSelectionState, refs: Sequence[str], available: dict[str, OfferedBook]) -> str:
    return _bullets([
        display_title(available[ref].title) if ref in available else (state.book_title_for(ref) or "كتاب")
        for ref in refs
    ])


def _dropped_book_lines(state: CourseSelectionState, dropped: Sequence[str]) -> str:
    return "\n".join(_BOOK_DROPPED.format(title=state.book_title_for(ref) or "كتاب") for ref in dropped)


def _select_books(
    numbers: Sequence[int], state: CourseSelectionState, notice: str, kept_courses: tuple[str, ...],
    available_books: dict[str, OfferedBook],
) -> "AssistantTurn":
    if not state.book_menu:
        return AssistantTurn(_NEED_BOOK_MENU)
    if not numbers:
        return AssistantTurn(_BOOK_USAGE)
    missing = [number for number in numbers if not 1 <= number <= len(state.book_menu)]
    if missing:
        return AssistantTurn(_BOOK_OUT_OF_RANGE.format(numbers=_numbers_text(missing)))
    chosen = tuple(state.book_menu[number - 1] for number in numbers)
    gone = [entry for entry in chosen if entry.ref not in available_books]
    if gone:
        return AssistantTurn(_BOOK_GONE.format(title=gone[0].title))
    if len({entry.course for entry in chosen}) > MAX_SELECTED_COURSE_REFS or len(chosen) > MAX_SELECTED_BOOKS:
        return AssistantTurn(_BOOKS_TOO_MANY.format(courses=MAX_SELECTED_COURSE_REFS, books=MAX_SELECTED_BOOKS))
    new, clear = _transition(
        state, selected=kept_courses, books=tuple(entry.ref for entry in chosen), lessons=(), files=(),
    )
    return AssistantTurn(_join(notice, _BOOKS_CHOSEN + "\n" + _bullets([entry.title for entry in chosen]), _ASK), new, clear)


def execute_assistant_command(
    command: AssistantCommand,
    state: CourseSelectionState,
    offered: Sequence[OfferedCourse],
    books: Sequence[OfferedBook] | None = None,
    still_available_books: Sequence[OfferedBook] = (),
    *,
    known_titles: Mapping[str, str] | None = None,
) -> AssistantTurn:
    """Answer one command from the stored state and what is selectable now.

    Every command first drops a chosen course the library no longer offers
    (enrolment ended, content withdrawn) and says so.  ``books`` (M13 T20) are
    the books the library offers now for :func:`book_scope`; ``None`` means
    they were not read (a course command), and the chosen books are then
    kept as they are.  ``books`` may be cut to the menu's length; whether a
    chosen book is still available is read from ``books`` together with
    ``still_available_books`` -- the books of :func:`book_refs_to_check` the
    library still offers, read without any cut.  ``known_titles`` name the
    chosen courses the menu snapshot cannot (:func:`untitled_course_refs`).
    """

    if command.kind == "help":
        # The index changes nothing (2026-11-10).
        return AssistantTurn(HELP_INDEX["en" if command.english else "ar"])
    available = {course.ref: course for course in offered}
    kept, dropped = _prune(state, available)
    notice = _dropped_lines(state, dropped, known_titles)
    if books is not None:
        available_books = {book.ref: book for book in still_available_books}
        available_books.update((book.ref, book) for book in books)
        kept_books = tuple(ref for ref in state.books if ref in available_books)
        dropped_books = tuple(ref for ref in state.books if ref not in available_books)
        notice = "\n".join(part for part in (notice, _dropped_book_lines(state, dropped_books)) if part)
        state_kept_books = kept_books
    else:
        available_books = {}
        state_kept_books = state.books
    if command.kind == "books":
        if not offered:
            new, clear = _transition(state, menu=(), selected=(), book_menu=(), books=(), numbers_for="courses")
            return AssistantTurn(_join(notice, _NO_COURSES), new, clear)
        shown = tuple(books or ())[:MAX_MENU_BOOKS]
        if not shown:
            new, clear = _transition(state, selected=kept, book_menu=(), books=(), numbers_for="courses")
            return AssistantTurn(_join(notice, _NO_BOOKS), new, clear)
        book_menu = tuple(BookMenuEntry(book.ref, display_title(book.title), book.course_key) for book in shown)
        new, clear = _transition(
            state, selected=kept, book_menu=book_menu, books=state_kept_books, numbers_for="books",
        )
        # The stored menu may be shorter than ``shown`` (``fit_document``):
        # the lines are rendered from what is stored, so numbers match.
        shown = shown[:len(new.book_menu)]
        several_courses = len({book.course_key for book in shown}) > 1
        lines = "\n".join(
            f"{index}. {entry.title}"
            + (f" ({display_title(book.course_title)})" if several_courses and book.course_title else "")
            + (_LIST_CHOSEN_MARK if entry.ref in state_kept_books else "")
            for index, (entry, book) in enumerate(zip(new.book_menu, shown, strict=True), start=1)
        )
        return AssistantTurn(_join(notice, _BOOKS_HEADER + "\n" + lines, _BOOKS_FOOTER), new, clear)
    if command.kind == "book_select" or (command.kind == "select" and command.bare and state.numbers_for == "books"):
        return _select_books(command.numbers, replace(state, books=state_kept_books), notice, kept, available_books)
    if command.kind == "list":
        if not offered:
            new, clear = _transition(state, menu=(), selected=(), book_menu=(), books=(), numbers_for="courses")
            return AssistantTurn(_join(notice, _NO_COURSES), new, clear)
        shown = tuple(offered)[:MAX_MENU_COURSES]
        menu = tuple(CourseMenuEntry(course.ref, display_title(course.title)) for course in shown)
        new, clear = _transition(state, menu=menu, selected=kept, books=state_kept_books, numbers_for="courses")
        # Rendered from the stored (possibly trimmed) menu, so numbers match.
        lines = "\n".join(
            f"{index}. {entry.title}{_LIST_CHOSEN_MARK if entry.ref in kept else ''}"
            for index, entry in enumerate(new.menu, start=1)
        )
        return AssistantTurn(_join(notice, _LIST_HEADER + "\n" + lines, _LIST_FOOTER), new, clear)
    if command.kind == "show":
        new, clear = _transition(state, selected=kept, books=state_kept_books)
        if not kept and not state_kept_books and not state.lessons and not state.files:
            return AssistantTurn(_join(notice, _SHOW_NONE), new, clear)
        titles = [_title(state, ref, available, known_titles) for ref in kept]
        courses = (_SHOW + "\n" + _bullets(titles)) if kept else ""
        chosen_books = (
            _SHOW_BOOKS + "\n" + _book_lines(state, state_kept_books, available_books)
        ) if state_kept_books else ""
        lessons = (_SHOW_LESSONS + "\n" + _bullets([entry.title for entry in state.lessons])) if state.lessons else ""
        files = (_SHOW_FILES + "\n" + _bullets([entry.title for entry in state.files])) if state.files else ""
        return AssistantTurn(_join(notice, courses, chosen_books, lessons, files), new, clear)
    if command.kind == "clear":
        new = fit_document(replace(state, selected=(), books=(), lessons=(), files=()))
        return AssistantTurn(_CLEARED if _has_material(state) else _CLEARED_NOTHING, new, True)
    # select
    if not state.menu:
        return AssistantTurn(_NEED_MENU)
    if not command.numbers:
        return AssistantTurn(_USAGE)
    if len(command.numbers) > MAX_SELECTED_COURSES:
        # Bare numbers are parsed up to the book bound; courses take eight.
        return AssistantTurn(_TOO_MANY.format(courses=MAX_SELECTED_COURSE_REFS, chapters=MAX_SELECTED_CHAPTERS))
    missing = [number for number in command.numbers if not 1 <= number <= len(state.menu)]
    if missing:
        return AssistantTurn(_OUT_OF_RANGE.format(numbers="، ".join(str(number) for number in missing)))
    chosen = tuple(state.menu[number - 1] for number in command.numbers)
    gone = [entry for entry in chosen if entry.ref not in available]
    if gone:
        return AssistantTurn(_GONE.format(title=gone[0].title))
    courses = [available[entry.ref] for entry in chosen]
    refs = {ref for course in courses for ref in course.course_refs}
    if len(refs) > MAX_SELECTED_COURSE_REFS or sum(course.chapter_count for course in courses) > MAX_SELECTED_CHAPTERS:
        return AssistantTurn(_TOO_MANY.format(courses=MAX_SELECTED_COURSE_REFS, chapters=MAX_SELECTED_CHAPTERS))
    new, clear = _transition(
        state, selected=tuple(entry.ref for entry in chosen), books=(), numbers_for="courses",
        lessons=(), files=(),
    )
    return AssistantTurn(_join(_CHOSEN + "\n" + _bullets([entry.title for entry in chosen]), _ASK), new, clear)


def unavailable_selection_turn(
    state: CourseSelectionState,
    *,
    dropped_refs: Sequence[str],
    over_limit: bool,
    offered_titles: dict[str, str] | None = None,
    dropped_books: Sequence[str] = (),
    known_titles: Mapping[str, str] | None = None,
) -> AssistantTurn:
    """Reply to a question whose stored choice cannot be honoured as it stands.

    The question is not answered: answering it from fewer (or no) courses
    without saying so would mislead.  Withdrawn courses leave the choice and
    the student is asked to send the question again.  ``dropped_books``
    (M13 T20) are chosen books no longer available; they leave the choice
    the same way.  ``known_titles`` name the chosen courses the menu
    snapshot cannot (:func:`untitled_course_refs`).
    """

    if dropped_books:
        books = tuple(ref for ref in state.books if ref not in set(dropped_books))
        new, clear = _transition(state, selected=state.selected, books=books)
        if books:
            status = _BOOKS_CHOSEN + "\n" + _bullets([state.book_title_for(ref) or "كتاب" for ref in books])
        elif state.selected:
            status = _CHOSEN + "\n" + _bullets([_course_name(state, ref, known_titles) for ref in state.selected])
        else:
            status = _DROPPED_ALL
        return AssistantTurn(_join(_dropped_book_lines(state, dropped_books), status, _RESEND), new, clear)
    if dropped_refs:
        kept = tuple(ref for ref in state.selected if ref not in set(dropped_refs))
        new, clear = _transition(state, selected=kept)
        titles = [(offered_titles or {}).get(ref) or _course_name(state, ref, known_titles) for ref in kept]
        status = (_CHOSEN + "\n" + _bullets(titles)) if kept else _DROPPED_ALL
        return AssistantTurn(_join(_dropped_lines(state, dropped_refs, known_titles), status, _RESEND), new, clear)
    if over_limit:
        return AssistantTurn(_SELECTION_TOO_LARGE)
    return AssistantTurn(_RESEND)


# ---------------------------------------------------------------------------
# Lessons and own files (2026-11-05)
# ---------------------------------------------------------------------------


def needs_material(command: AssistantCommand, state: CourseSelectionState) -> str | None:
    """Which list a command reads: ``"lessons"``, ``"files"`` or ``None``.

    A bare number refers to whichever list was shown last; ``/امسح`` and
    ``/ملف`` read the file list fresh, so a deleted or failed file is never
    chosen from a stale snapshot.
    """

    if command.kind in {"lessons", "lesson_select"} or (
        command.kind == "select" and command.bare and state.numbers_for == "lessons"
    ):
        return "lessons"
    if command.kind in {"files", "file_select", "file_delete"} or (
        command.kind == "select" and command.bare and state.numbers_for == "files"
    ):
        return "files"
    return None


def execute_material_command(
    command: AssistantCommand,
    state: CourseSelectionState,
    *,
    lessons: Sequence[LessonLine] | None = None,
    files: Sequence[OwnFileLine] | None = None,
) -> AssistantTurn:
    """Answer ``/دروس``, ``/درس``, ``/ملفاتي``, ``/ملف``, ``/امسح`` (or a bare number for them).

    ``lessons``/``files`` are what the library offers now for the chosen
    courses (read by the dispatcher).  Pure, like :func:`execute_assistant_command`.
    """

    kind = command.kind
    if kind == "select":
        kind = "lesson_select" if state.numbers_for == "lessons" else "file_select"
    if kind in {"lessons", "lesson_select"}:
        if not state.selected:
            return AssistantTurn(_NEED_COURSE_FOR_LESSONS)
        offered = {line.ref: line for line in (lessons or ())}
        if kind == "lessons":
            shown = tuple(lessons or ())[:MAX_MENU_LESSONS]
            if not shown:
                return AssistantTurn(_NO_LESSONS, *_transition(state, selected=state.selected, lesson_menu=()))
            menu = tuple(ScopedEntry(line.ref, line.title, line.course) for line in shown)
            new, clear = _transition(state, selected=state.selected, lesson_menu=menu, numbers_for="lessons")
            chosen = {entry.ref for entry in state.lessons}
            lines = "\n".join(
                f"{index}. {entry.title}{_LIST_CHOSEN_MARK if entry.ref in chosen else ''}"
                for index, entry in enumerate(new.lesson_menu, start=1)
            )
            return AssistantTurn(_join(_LESSONS_HEADER + "\n" + lines, _LESSONS_FOOTER), new, clear)
        if not state.lesson_menu:
            return AssistantTurn(_NEED_LESSON_MENU)
        if not command.numbers:
            return AssistantTurn(_LESSON_USAGE)
        missing = [n for n in command.numbers if not 1 <= n <= len(state.lesson_menu)]
        if missing:
            return AssistantTurn(_LESSON_OUT_OF_RANGE.format(numbers=_numbers_text(missing)))
        picked = tuple(state.lesson_menu[n - 1] for n in command.numbers)
        gone = [entry for entry in picked if entry.ref not in offered]
        if gone:
            return AssistantTurn(_LESSON_OUT_OF_RANGE.format(numbers=_numbers_text(
                [n for n in command.numbers if state.lesson_menu[n - 1] in gone])))
        # Student-modes plan 2026-11-09 (owner): a choice replaces the one
        # before it -- choosing lessons drops chosen files (they were merged).
        new, clear = _transition(state, selected=state.selected, books=(), files=(), lessons=picked[:MAX_SELECTED_LESSONS])
        return AssistantTurn(_join(_LESSONS_CHOSEN + "\n" + _bullets([e.title for e in picked]), _ASK), new, clear)
    # own files
    if not state.selected:
        return AssistantTurn(_NEED_COURSE_FOR_FILES)
    current = {line.ref: line for line in (files or ())}
    if kind == "files":
        shown = tuple(files or ())[:MAX_MENU_FILES]
        if not shown:
            new, clear = _transition(state, selected=state.selected, file_menu=(), files=(), numbers_for="courses")
            return AssistantTurn(_NO_FILES, new, clear)
        menu = tuple(ScopedEntry(line.ref, line.title, line.course) for line in shown)
        kept = tuple(entry for entry in state.files if entry.ref in current and current[entry.ref].state == "active")
        new, clear = _transition(state, selected=state.selected, file_menu=menu, files=kept, numbers_for="files")
        chosen = {entry.ref for entry in kept}
        lines = "\n".join(
            f"{index}. {entry.title} — {_FILE_STATUS.get(current[entry.ref].state, '⏳ بيتجهز')}"
            f"{_LIST_CHOSEN_MARK if entry.ref in chosen else ''}"
            for index, entry in enumerate(new.file_menu, start=1)
        )
        return AssistantTurn(_join(_FILES_HEADER + "\n" + lines, _FILES_FOOTER), new, clear)
    if not state.file_menu:
        return AssistantTurn(_NEED_FILE_MENU)
    if not command.numbers:
        return AssistantTurn(_DELETE_USAGE if kind == "file_delete" else _FILE_USAGE)
    missing = [n for n in command.numbers if not 1 <= n <= len(state.file_menu)]
    if missing:
        return AssistantTurn(_FILE_OUT_OF_RANGE.format(numbers=_numbers_text(missing)))
    picked = tuple(state.file_menu[n - 1] for n in command.numbers)
    gone = [entry for entry in picked if entry.ref not in current]
    if gone:
        return AssistantTurn(_FILE_GONE.format(title=gone[0].title))
    if kind == "file_delete":
        entry = picked[0]
        new, clear = _transition(
            state, selected=state.selected,
            file_menu=tuple(item for item in state.file_menu if item.ref != entry.ref),
            files=tuple(item for item in state.files if item.ref != entry.ref),
        )
        return AssistantTurn(_FILE_DELETED.format(title=entry.title), new, clear, delete_file=entry.ref)
    not_ready = [entry for entry in picked if current[entry.ref].state != "active"]
    if not_ready:
        entry = not_ready[0]
        return AssistantTurn(_FILE_NOT_READY.format(
            title=entry.title, status=_FILE_STATUS.get(current[entry.ref].state, "⏳ بيتجهز")))
    # Student-modes plan 2026-11-09 (owner): choosing files drops chosen lessons.
    new, clear = _transition(state, selected=state.selected, books=(), lessons=(), files=picked[:MAX_SELECTED_FILES])
    return AssistantTurn(_join(_FILES_CHOSEN + "\n" + _bullets([e.title for e in picked]), _ASK), new, clear)
