"""What the model returns from a tax report. Amounts and rates stay as written; Python parses them."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class RateStatement(BaseModel):
    jurisdiction: str = Field("", description="Country or tax jurisdiction, as written")
    rate_text: str = Field("", description="The rate exactly as written, e.g. '25.17%'")
    basis: Literal["statutory", "effective", "stated by management"] = "statutory"
    quote: str = Field("", max_length=200, description="Short verbatim snippet from the page")
    page: int | None = Field(None, description="Page number from the [p.N] marker")


class LossStatement(BaseModel):
    jurisdiction: str = ""
    kind: Literal["business loss", "unabsorbed depreciation", "NOL"] = "business loss"
    amount_text: str = Field("", description="The amount exactly as written, or the words if it was fully used")
    as_of_text: str = Field("", description="The date the balance is stated as at, as written")
    expiry_text: str = ""
    quote: str = Field("", max_length=200)
    page: int | None = None


class Exposure(BaseModel):
    issue: str = ""
    jurisdiction: str = ""
    period: str = ""
    amount_text: str = ""
    risk_grade_text: str = ""
    quote: str = Field("", max_length=200)
    page: int | None = None


class TaxFindings(BaseModel):
    rates: list[RateStatement] = []
    losses: list[LossStatement] = []
    exposures: list[Exposure] = []
