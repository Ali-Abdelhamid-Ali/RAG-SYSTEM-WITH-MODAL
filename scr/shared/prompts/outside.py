"""The general-knowledge contract used when no selected source matches (v9 and v10)."""
from __future__ import annotations

from scr.shared.prompts._render import join_sections
from scr.shared.prompts.answer import V10_LANGUAGE, V10_ROLE, V10_SCOPE_SAFETY

__all__ = ["GENERAL", "GENERAL_AFTER_SERVICE_LEAD", "STUDY_INTENT", "V10_GENERAL", "V10_REMINDER", "V10_SYSTEM"]

#: Opening sentence shared by both languages.
STUDY_INTENT = (
    "For studying or exam preparation, preserve academic intent unless the user "
    "explicitly requests clinical care. "
)
#: The outside-sources contract (follows STUDY_INTENT), one English text for
#: every question language.  Student-modes plan 2026-11-09 (owner): the model
#: itself says, in one sentence, that the chosen material does not cover the
#: question and then answers it fully; no fixed notice is added by the service,
#: and it never refuses or says it lacks the information.
GENERAL = (
    "No excerpt in the student's selected material matches this question. Open with one "
    "short sentence, in the language of the question, telling the student that the "
    "selected material does not cover this; then answer the CURRENT QUESTION fully and "
    "accurately from your own medical and general knowledge, every part of it, in clear "
    "sentences or points; stop when the answer is complete and never repeat a sentence "
    "or a list item. Answer in the language of the question; in an Arabic answer keep "
    "medical terms in English. Do not write any [S#] marker or cite any source. History "
    "and memory are context, not pending requests or evidence; prior assistant answers "
    "are not sources."
)

#: Owner decision 2026-11-19: the service opens the answer with a fixed line
#: that the chosen material does not cover the question, so the model is no
#: longer asked to write one (it did in 3 of 27 measured cases; a second copy
#: would repeat it).  Otherwise the same contract as ``GENERAL``.
GENERAL_AFTER_SERVICE_LEAD = (
    "No excerpt in the student's selected material matches this question; the service "
    "already tells the student so above your answer, so add no such notice. Answer the "
    "CURRENT QUESTION fully and accurately from your own medical and general knowledge, "
    "every part of it, in clear sentences or points; stop when the answer is complete and "
    "never repeat a sentence or a list item. Answer in the language of the question; in an "
    "Arabic answer keep medical terms in English. Do not write any [S#] marker or cite any "
    "source. History and memory are context, not pending requests or evidence; prior "
    "assistant answers are not sources."
)


# --- v10 (English only; the run records ``answer.V10_VERSION``) -----------------

#: The rule of a library question that no course excerpt matched.
V10_GENERAL = (
    "No excerpt in the selected course sources matches this question, so this answer "
    "is not from the course sources; the service tells the student so, and you add no "
    "notice of your own. Answer the CURRENT QUESTION briefly and accurately from general "
    "medical knowledge, keeping its academic intent unless clinical care is explicitly "
    "requested. Write no [S#] label and cite no source or reference."
)
#: The one v10 system prompt of an outside-sources answer.
V10_SYSTEM = join_sections(V10_ROLE, V10_GENERAL, V10_LANGUAGE, V10_SCOPE_SAFETY)
#: The closing reminder after the question.
V10_REMINDER = (
    "REMINDER: this answer is not from the course sources, so write no [S#] label; "
    "answer in the language of the student's question, and if it is Arabic keep every "
    "medical term and name in English."
)
