"""The reviewed native schema required by runtime, evaluation and rollout gates.

Keep the literal here; migration revisions retain their historical identifiers.
The revision graph test independently verifies that this is its single head.
"""
from typing import Final

__all__ = ["CURRENT_SCHEMA_REVISION"]

CURRENT_SCHEMA_REVISION: Final[str] = "20261125_int_delivery_cursor"
