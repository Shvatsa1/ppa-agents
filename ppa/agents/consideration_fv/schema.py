"""What the model returns for an earn-out. Amounts stay as written; Python parses them."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Quote(BaseModel):
    clause: str | None = Field(None, description="Clause or schedule as printed")
    page: int | None = Field(None, description="Page number from the [p.N] markers, if given")
    quote: str = Field(..., max_length=200, description="Verbatim snippet copied from the exhibit")


class Tranche(BaseModel):
    tranche_id: str = Field(..., description="Short id, e.g. SG1-Y1-revenue")
    seller_group: int = Field(..., description="1 or 2")
    kind: Literal["annual", "deferred", "catch_up"]
    metric: Literal["revenue", "ebitda", "none"]
    period_start_text: str = ""
    period_end_text: str = ""
    payment_date_text: str = ""
    target_text: str = ""
    threshold_text: str | None = None
    payout_rule: Literal[
        "linear_between_threshold_and_target",
        "all_or_nothing",
        "proportional_to_achievement",
        "fixed",
        "other",
    ]
    payout_rule_text: str = ""
    max_amount_text: str = ""
    catch_up_rule_text: str | None = None
    quotes: list[Quote] = []


class PayoffTable(BaseModel):
    tranches: list[Tranche] = []
