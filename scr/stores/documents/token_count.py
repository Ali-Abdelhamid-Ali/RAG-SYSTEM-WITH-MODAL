"""Offline chunk-sizing estimate. NEVER valid for a serving prompt budget.

**Do not use this for any prompt, context, memory, or answer budget.**

``count_tokens`` counts word and punctuation runs with a regex.  That is a
reasonable, cheap, deterministic proxy for deciding how to *split a document
into chunks offline*, which is its only sanctioned use: the chunk size it
produces is compared only against other values produced by itself, and no
model request depends on it.

It is wrong for a serving budget, and specifically wrong for Arabic.  A real
BPE tokenizer emits several tokens for a single Arabic word, so this count
*underestimates* an Arabic prompt by a large factor and a budget built on it
can overflow the serving context window.  The repository previously compared
this count and a UTF-8 byte bound against the same nominal ceiling even though
the two disagree by roughly an order of magnitude for Arabic, so the same
prompt was accepted on one path and rejected on another.

Serving budgets must come from ``scr.prompt_budget``: the exact chat-template
counter by default, and ``ConservativeUtf8TokenCounter`` (a true upper bound)
as the only sanctioned fallback.
"""

import re

_TOKEN_PATTERN = re.compile(r"\w+|[^\w\s]", flags=re.UNICODE)


def count_tokens(text: str) -> int:
    """Offline chunk-sizing approximation. Not a serving budget; see module docstring."""
    return len(_TOKEN_PATTERN.findall(text))
