"""Structured replies for the two model calls. Numbers are not taken from the billing call."""
from pydantic import BaseModel, Field


class BillingStatement(BaseModel):
    quote: str = Field(description="One sentence copied verbatim from the text. Do not paraphrase.")
    period: str | None = Field(default=None, description="The period the sentence names, copied as written, or null.")


class BillingExtract(BaseModel):
    statements: list[BillingStatement] = Field(default_factory=list)


class CsrpSuggestion(BaseModel):
    suggested: str = Field(description="One option from the decimal list, copied exactly as text. Not a calculated number.")
    factors: list[str] = Field(description="Short reasons. Each one must use a fact that was supplied.")
    quotes: list[str] = Field(default_factory=list, description="Verbatim quotes from the profile, or an empty list.")
