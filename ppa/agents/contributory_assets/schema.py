"""Structured replies for the two mapping calls. The model assigns columns and grades; it does not total pay."""
from typing import Literal

from pydantic import BaseModel, Field


class ColumnGuess(BaseModel):
    """Column letters (A, B, C) for an employee sheet whose headers were not matched."""
    header_row: int = Field(ge=1, description="1-based row that holds the column titles")
    designation: str | None = None
    grade: str | None = None
    department: str | None = None
    entity: str | None = None
    location: str | None = None
    currency: str | None = None
    annual_pay: str | None = None
    monthly_pay: str | None = None
    pay: str | None = None
    joining_date: str | None = None
    exit_date: str | None = None
    status: str | None = None
    employment_type: str | None = None
    employee_id: str | None = None
    headcount: str | None = None


class GradeAssignment(BaseModel):
    item: str = Field(description="The designation or band, copied exactly")
    grade: Literal["1", "2", "3", "4"] = Field(
        description="Which of the four grades this designation belongs to. 1 is the most senior.")
    reason: str = Field(max_length=200)


class GradeMapReply(BaseModel):
    assignments: list[GradeAssignment]
