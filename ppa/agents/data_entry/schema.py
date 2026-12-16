from typing import Literal

from pydantic import BaseModel, Field


class RowMapping(BaseModel):
    row: int = Field(description="Row number from the input list")
    fsa_id: str = Field(description="Canonical id, or 'unmapped', or 'ignore'")
    confidence: Literal["high", "medium", "low"]
    reasoning: str = Field(max_length=300)


class MappingBatch(BaseModel):
    table_is: Literal["statement", "not_a_statement"] = Field(
        default="statement", description="'not_a_statement' when the rows are customers, people, places or products")
    mappings: list[RowMapping]
