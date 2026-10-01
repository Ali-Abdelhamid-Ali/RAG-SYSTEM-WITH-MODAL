"""Offline token estimate used consistently for routing and chunking."""

import re

_TOKEN_PATTERN = re.compile(r"\w+|[^\w\s]", flags=re.UNICODE)


def count_tokens(text: str) -> int:
    """Language-agnostic approximation that never downloads a tokenizer at request time."""
    return len(_TOKEN_PATTERN.findall(text))
