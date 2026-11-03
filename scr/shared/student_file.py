"""The status vocabulary of a student's own file, declared once for every slice (platform).

``library_api.student_file_status`` maps the library core's private-resource
states onto it; the channels (mobile API, later Raven) show it as is.
"""

from __future__ import annotations

from typing import Literal, get_args

__all__ = ["STUDENT_FILE_STATUSES", "StudentFileStatus"]

StudentFileStatus = Literal["processing", "ready", "failed", "deleting"]
STUDENT_FILE_STATUSES: frozenset[str] = frozenset(get_args(StudentFileStatus))
