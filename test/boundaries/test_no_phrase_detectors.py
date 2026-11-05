"""No word list or regex on the student's words decides a route (owner, 2026-11-05).

The turn analysis (``scr/shared/prompts/turn.py``) replaced these detectors;
this fails if one of them returns to production code.
"""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REMOVED = (
    "is_social_turn", "refers_to_unsent_image", "_unsent_image_turn", "_SUMMARY_SELF_DESCRIPTION",
    "_SUMMARY_ACKNOWLEDGEMENTS", "ends_on_lead_in", "_CLARIFICATION_PATTERNS",
    "unresolved_reference_clarification", "_is_native_referential_followup",
)


@pytest.mark.parametrize("name", REMOVED)
def test_a_removed_phrase_detector_does_not_return(name):
    offenders = [
        str(path.relative_to(ROOT)) for path in (ROOT / "scr").rglob("*.py")
        if name in path.read_text(encoding="utf-8")
        and path.relative_to(ROOT).as_posix() != "scr/shared/prompts/turn.py"  # its docstring names them
    ]
    assert offenders == []
