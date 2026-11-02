"""Presentation rules shared by native answers; never strip scientific symbols."""
import re

from scr.shared.prompts import style as style_prompts

# Pictographs, flags, emoji modifiers, keycaps and presentation selectors.
_EMOJI = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u20E3]|[0-9#*]\uFE0F?\u20E3")
#: The presentation rules every native answer carries (``scr/shared/prompts/style.py``).
STYLE_INSTRUCTION = style_prompts.STYLE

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
