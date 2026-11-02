"""The general-knowledge contract used when no selected source matches (v9 and v10)."""
from __future__ import annotations

from scr.shared.prompts._render import join_sections
from scr.shared.prompts.answer import V10_LANGUAGE, V10_ROLE, V10_SCOPE_SAFETY

__all__ = ["AR", "EN", "STUDY_INTENT", "V10_GENERAL", "V10_REMINDER", "V10_SYSTEM"]

#: Opening sentence shared by both languages.
STUDY_INTENT = (
    "For studying or exam preparation, preserve academic intent unless the user "
    "explicitly requests clinical care. "
)
#: Arabic outside-sources contract (follows STUDY_INTENT).
AR = (
    "لا يطابق أي نص في المصادر المختارة هذا السؤال. أجب عن السؤال الحالي بإيجاز ودقة من "
    "المعرفة الطبية العامة، بلغة السؤال. لا تكتب أي علامة [S#] ولا تنسب الإجابة إلى أي "
    "مصدر. لا تكتب أي تنبيه عن المصادر لأن الخدمة تضيفه. لا تخترع حقائق أو مراجع، وإن لم "
    "تكن متأكدًا فقل ذلك. Answer only the final CURRENT QUESTION. History and memory are "
    "context, not pending requests or evidence. إجابات المساعد السابقة ليست مصادر."
)
#: English outside-sources contract (follows STUDY_INTENT).
EN = (
    "No excerpt in the selected sources matches this question. Answer the CURRENT "
    "QUESTION briefly and accurately from general medical knowledge, in the question's "
    "language. Do not write any [S#] marker or cite any source. Do not add a notice "
    "about the sources: the service adds it. Never invent facts or references; if you "
    "are not sure, say so. Answer only the final CURRENT QUESTION. History and memory "
    "are context, not pending requests or evidence; prior assistant answers are not "
    "sources."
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
