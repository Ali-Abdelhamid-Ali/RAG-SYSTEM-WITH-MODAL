"""Bidi display of an Arabic answer that keeps English medical terms (owner, 2026-11-02).

An Arabic answer keeps every medical term in English, so one line mixes
right-to-left and left-to-right text.  Raven sanitises HTML (a ``<bdi>`` may not
survive) and the mobile app shows plain text, so the order is fixed with
Unicode controls only, at the presentation edge:

* every left-to-right run inside an Arabic message (English words, numbers
  with their units, codes, ``{{n}}`` citation markers and an English term in
  parentheses) is wrapped in ``LRI`` (U+2066) ... ``PDI`` (U+2069);
* the message opens with ``RLM`` (U+200F), after the first line's markdown
  prefix (a heading ``#``, a bullet or a list number), so markdown still parses.

A message is Arabic when its first strong character is Arabic, or when Arabic
letters are at least half of its letters (an Arabic answer that opens with an
English heading).  Any other text (an English answer, even with the Arabic
sources header) is returned unchanged.  The function is pure and idempotent:
the marks it adds are removed before it runs again.  Stored answers never carry
them, so every parser of the stored text keeps working.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
import re
import unicodedata
from typing import Mapping

from scr.shared.env_flags import strict_boolean

__all__ = [
    "BIDI_ISOLATION_ENABLED_ENV",
    "BidiSettings",
    "LRI",
    "PDI",
    "RLM",
    "isolate_ltr_runs",
]

#: Whether the presentation edges isolate left-to-right runs (default on).
BIDI_ISOLATION_ENABLED_ENV = "RAVEN_BIDI_ISOLATION_ENABLED"

LRI = "⁦"
PDI = "⁩"
RLM = "‏"

#: A citation marker of the delivered text, kept whole inside one run.
_MARKER = re.compile(r"\{\{[0-9]{1,4}\}\}")
#: The markdown block prefix of a line (indent, heading, quote, bullet, list number).
_LINE_PREFIX = re.compile(r"[ \t]*(?:(?:#{1,6}|>|[-*+•]|[0-9]{1,9}[.)])[ \t]+)*")
#: Characters that may sit between two parts of one run (never at its ends).
_JOIN_CLASSES = frozenset({"WS", "CS", "ES", "ET", "ON"})
#: Markdown syntax splits runs, so emphasis and code markers stay outside them.
_NEVER_JOIN = frozenset("*_`#|‏‎")
#: Neutral signs that end a run as part of a number (``10%``, ``37 °C``).
_UNIT_SIGNS = frozenset("%°‰")
_CLOSING = {"(": ")", "[": "]"}
#: Arabic letters at or above this share of all letters make the message Arabic.
_ARABIC_MAJORITY = 0.5


@dataclass(frozen=True, slots=True)
class BidiSettings:
    """``RAVEN_BIDI_ISOLATION_ENABLED``: read once at a composition edge."""

    enabled: bool = True

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "BidiSettings":
        env = os.environ if environ is None else environ
        return cls(enabled=strict_boolean(BIDI_ISOLATION_ENABLED_ENV, env.get(BIDI_ISOLATION_ENABLED_ENV), default=True))

    def present(self, text: str) -> str:
        """``isolate_ltr_runs`` when enabled, else the text unchanged."""
        return isolate_ltr_runs(text) if self.enabled else text


def _bidi_class(char: str) -> str:
    return unicodedata.bidirectional(char)


def _is_arabic_strong(char: str) -> bool:
    return _bidi_class(char) in {"R", "AL"}


def _is_ltr_core(char: str) -> bool:
    return _bidi_class(char) in {"L", "EN"}


def _strip_marks(text: str) -> str:
    """Remove the marks this module adds (so a second pass is a no-op)."""
    stripped = text.replace(LRI, "").replace(PDI, "")
    return stripped.replace(RLM, "", 1) if RLM in stripped[:16] else stripped


def _is_arabic_message(text: str) -> bool:
    arabic = latin = 0
    first_strong: str | None = None
    for char in text:
        kind = _bidi_class(char)
        if kind in {"R", "AL"}:
            arabic += 1
            first_strong = first_strong or "rtl"
        elif kind == "L":
            latin += 1
            first_strong = first_strong or "ltr"
    if arabic == 0:
        return False
    return first_strong == "rtl" or arabic >= _ARABIC_MAJORITY * (arabic + latin)


def _core_end(line: str, index: int) -> int | None:
    """The end of the run atom at ``index``: a marker, an LTR letter/digit or a unit sign."""
    marker = _MARKER.match(line, index)
    if marker is not None:
        return marker.end()
    if _is_ltr_core(line[index]):
        return index + 1
    return None


def _can_join(char: str) -> bool:
    return (
        char not in _NEVER_JOIN
        and not "؀" <= char <= "ۿ"
        and _bidi_class(char) in _JOIN_CLASSES
    )


def _run_end(line: str, start: int) -> int:
    """Extend a run from ``start`` over atoms and the neutral joiners between them."""
    end = _core_end(line, start) or start + 1
    index = end
    while index < len(line):
        atom_end = _core_end(line, index)
        if atom_end is not None:
            end = index = atom_end
            continue
        char = line[index]
        if char in _UNIT_SIGNS and _bidi_class(line[index - 1]) == "EN":
            end = index = index + 1
            continue
        if not _can_join(char):
            break
        index += 1
    return end


def _widen_brackets(line: str, start: int, end: int) -> tuple[int, int]:
    """Keep an English term's brackets with it, and close a bracket the run opened."""
    run = line[start:end]
    for opening, closing in _CLOSING.items():
        while run.count(opening) > run.count(closing) and end < len(line) and line[end] == closing:
            end += 1
            run = line[start:end]
        if start > 0 and end < len(line) and line[start - 1] == opening and line[end] == closing:
            start, end = start - 1, end + 1
            run = line[start:end]
    return start, end


def _isolate_line(line: str) -> str:
    prefix = _LINE_PREFIX.match(line)
    head = prefix.end() if prefix is not None else 0
    pieces = [line[:head]]
    index = head
    plain_from = head
    while index < len(line):
        if _core_end(line, index) is None:
            index += 1
            continue
        start, end = _widen_brackets(line, index, _run_end(line, index))
        start = max(start, plain_from)
        pieces.append(line[plain_from:start])
        pieces.append(LRI + line[start:end] + PDI)
        index = plain_from = end
    pieces.append(line[plain_from:])
    return "".join(pieces)


def isolate_ltr_runs(text: str) -> str:
    """Isolate every left-to-right run of an Arabic message; any other text is unchanged."""
    if not isinstance(text, str) or not text:
        return text
    clean = _strip_marks(text)
    if not _is_arabic_message(clean):
        return text
    lines = [_isolate_line(line) for line in clean.split("\n")]
    first = _LINE_PREFIX.match(lines[0])
    head = first.end() if first is not None else 0
    lines[0] = lines[0][:head] + RLM + lines[0][head:]
    return "\n".join(lines)
