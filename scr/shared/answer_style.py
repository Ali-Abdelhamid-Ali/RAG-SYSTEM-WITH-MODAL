"""Presentation rules shared by native answers; never strip scientific symbols."""
import re

# Pictographs, flags, emoji modifiers, keycaps and presentation selectors.
_EMOJI = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u20E3]|[0-9#*]\uFE0F?\u20E3")
STYLE_INSTRUCTION = (
    "Respond naturally in the language of the current question; answer Arabic greetings in Arabic. Greetings and casual conversation do not require course material. "
    "Use selected material only when relevant to this question; never answer a greeting with a lesson title. If the question is casual conversation or unrelated to the excerpts, ignore the excerpts and answer without citations (use kind insufficient_sources when JSON is required). "
    "Never use emoji. Preserve scientific notation. Do not write a sources footer or source disclaimer; the service adds it. "
    "For an explicit question about a particular document, say when the document does not establish the answer. "
)

def without_emoji(text: str) -> str:
    return _EMOJI.sub(lambda match: match.group() if match.group() in {"♀", "♂"} else "", text)

def is_social_turn(text: str) -> bool:
    # Exact complete turns only: never swallow a study question or anaphoric follow-up.
    value = re.sub(r"[ًٌٍَُِّْـ!?؟،,.]+", "", text.strip().lower())
    value = " ".join(value.split())
    return value in {
        "اهلا", "أهلا", "اهلاً", "مرحبا", "السلام عليكم", "وعليكم السلام", "هاي", "هلا",
        "ازيك", "إزيك", "كيف حالك", "اخبارك ايه", "إيه أخبارك", "انت مين", "أنت مين", "اسمك ايه", "ما اسمك", "who are you", "what is your name", "عامل ايه", "عامل إيه", "صباح الخير", "مساء الخير", "شكرا", "شكرًا", "تسلم",
        "hello", "hi", "hey", "thanks", "thank you", "how are you", "good morning", "good evening",
    }
