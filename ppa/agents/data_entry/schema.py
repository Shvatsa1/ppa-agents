from typing import Literal

from pydantic import BaseModel, Field


class RowMapping(BaseModel):
    row: int = Field(description="The row's number as given; the first row is 1")
    label: str = Field(description="The row's label exactly as given")
    fsa_id: str = Field(description="Canonical id, or 'unmapped', or 'ignore'")
    confidence: Literal["high", "medium", "low"]


class MappingBatch(BaseModel):
    table_is: Literal["statement", "not_a_statement"] = Field(
        default="statement", description="'not_a_statement' when the rows are customers, people, places or products")
    mappings: list[RowMapping]
