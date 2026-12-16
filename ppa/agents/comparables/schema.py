"""Structured replies for the comparables agent. Numbers are not asked of the model."""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class Quote(BaseModel):
    file: str = Field(description="File name the sentence was copied from")
    page: int | None = Field(None, description="Page number if the text has one, else null")
    text: str = Field(max_length=300, description="Verbatim sentence copied from that file")


class TargetProfile(BaseModel):
    description: str = Field(description="Two or three plain sentences on what the target does")
    service_lines: list[str] = Field(default_factory=list)
    customer_industries: list[str] = Field(default_factory=list)
    delivery_model: str = Field(description="How the work is delivered, in a short phrase")
    geographies: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(description="Five to fifteen search terms")
    quotes: list[Quote] = Field(default_factory=list)


class IndustryPick(BaseModel):
    name: str = Field(description="Copied exactly from the closed industry list")
    reason: str = Field(max_length=240)


class IndustryChoice(BaseModel):
    industries: list[IndustryPick] = Field(default_factory=list, max_length=3)


class WebPeer(BaseModel):
    name: str = Field(max_length=160, description="Company name as listed")
    symbol: str | None = Field(None, max_length=20, description="NSE symbol if a page states it, else null")


class WebPeers(BaseModel):
    peers: list[WebPeer] = Field(default_factory=list, max_length=25)


class PeerJudgement(BaseModel):
    symbol: str
    similarity: str = Field(pattern=r"^[1-5]$", description="1 unrelated, 5 the same services and customers")
    include: bool
    reason: str = Field(max_length=240, description="One sentence. Size alone is not a reason.")
    quote: str = Field(max_length=300, description="Verbatim phrase from that company's about text")

    @field_validator("similarity", mode="before")
    @classmethod
    def _digit(cls, value):
        return str(value).strip()


class PeerBatch(BaseModel):
    peers: list[PeerJudgement]
