"""Structured outputs for the Customer Attrition & CR agent's two model calls."""
from typing import Literal

from pydantic import BaseModel, Field


class LayoutGuess(BaseModel):
    """Where the customer names and yearly revenue sit, when the rules could not tell."""
    sheet: str = Field(description="Sheet name exactly as listed")
    header_row: int = Field(ge=1, description="1-based row holding the year headers (or the column titles)")
    customer_col: int = Field(ge=1, description="1-based column holding customer names")
    year_cols: list[int] = Field(description="1-based columns holding one year of revenue each")
    unit_hint: str | None = Field(default=None, description="Unit caption seen in the rows, copied as written")


class PairVerdict(BaseModel):
    pair: int = Field(description="Pair number from the input list")
    verdict: Literal["same", "different", "unsure"]
    confidence: Literal["high", "medium", "low"] = "medium"
    reason: str = Field(default="", max_length=300, description="Leave empty")


class PairJudgement(BaseModel):
    verdicts: list[PairVerdict]
