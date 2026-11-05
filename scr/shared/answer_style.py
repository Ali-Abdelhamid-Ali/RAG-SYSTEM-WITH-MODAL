"""Presentation rules shared by native answers; never strip scientific symbols."""
import re

from scr.shared.prompts import style as style_prompts

# Pictographs, flags, emoji modifiers, keycaps and presentation selectors.
_EMOJI = re.compile(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D\u20E3]|[0-9#*]\uFE0F?\u20E3")
#: The presentation rules every native answer carries (``scr/shared/prompts/style.py``).
STYLE_INSTRUCTION = style_prompts.STYLE

def without_emoji(text: str) -> str:
    return _EMOJI.sub(lambda match: match.group() if match.group() in {"♀", "♂"} else "", text)
