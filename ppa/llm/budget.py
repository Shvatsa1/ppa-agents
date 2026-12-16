"""How many items one structured reply may carry so that it stays under an output-token budget.

The estimate is read from the item's pydantic schema, not from any one file: every field costs its key and
punctuation, a string costs its declared `max_length` (or a default when it has none), a Literal costs its longest
option, a number a few tokens. Characters per token is taken low (3) so the estimate errs on the long side:
on the Tata Elxsi public run the largest mapping reply was 939 output tokens for 16 rows (59 per row), against
the estimate's 153 per row.
"""
from __future__ import annotations

import math
import typing

from pydantic import BaseModel

CHARS_PER_TOKEN = 3
UNBOUNDED_STR_TOKENS = 24        # a string field with no max_length: an id or a short label
NUMBER_TOKENS = 4
FIELD_OVERHEAD_TOKENS = 3        # quotes, colon, comma
ENVELOPE_TOKENS = 20             # the outer object and list brackets
OUTPUT_BUDGET_TOKENS = 4000      # per model reply (spec item 4)


def _tokens(text_len: int) -> int:
    return math.ceil(text_len / CHARS_PER_TOKEN)


def item_tokens(model: type[BaseModel]) -> int:
    total = 0
    for name, f in model.model_fields.items():
        total += _tokens(len(name)) + FIELD_OVERHEAD_TOKENS
        ann = f.annotation
        if typing.get_origin(ann) is typing.Literal:
            total += _tokens(max(len(str(o)) for o in typing.get_args(ann))) + 1
        elif ann in (int, float, bool):
            total += NUMBER_TOKENS
        else:
            max_len = next((m.max_length for m in f.metadata if getattr(m, "max_length", None)), None)
            total += _tokens(max_len) if max_len else UNBOUNDED_STR_TOKENS
    return total


def items_per_call(model: type[BaseModel], budget: int = OUTPUT_BUDGET_TOKENS) -> int:
    """At least 1, so a single oversized item still gets its own call."""
    return max(1, (budget - ENVELOPE_TOKENS) // item_tokens(model))


def batches(items: list, model: type[BaseModel], budget: int = OUTPUT_BUDGET_TOKENS) -> list[list]:
    n = items_per_call(model, budget)
    return [items[i:i + n] for i in range(0, len(items), n)] or [[]]
