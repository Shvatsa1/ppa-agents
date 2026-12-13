"""Structured replies for the order-book agent. The model names columns and quotes documents. It does not calculate."""
from pydantic import BaseModel, Field


class AmountColumn(BaseModel):
    column: str = Field(description="Column letter, as in the preview")
    period_text: str = Field(default="", description="Period copied from that header cell. Empty if the header states no period.")


class OrderBookLayout(BaseModel):
    """Where the customers and the amounts sit, when the column words were not recognised."""
    header_row: int = Field(ge=1, description="1-based row holding the column titles")
    customer_column: str = Field(description="Column letter of the customer names")
    sow_column: str | None = Field(default=None, description="Column letter of the contract or SOW reference, if there is one")
    type_column: str | None = None
    start_column: str | None = None
    end_column: str | None = None
    amount_columns: list[AmountColumn] = Field(description="Columns that hold order-book amounts, not a total column")
    unit_caption: str | None = Field(default=None, description="Unit caption copied from the rows, or null")


class SowItem(BaseModel):
    """Quotes copied from one statement of work. No figures except those copied inside a quote."""
    customer_quote: str = Field(description="Verbatim words naming the customer")
    sow_quote: str = Field(default="", description="Verbatim words naming the SOW or work-order number")
    end_quote: str = Field(default="", description="Verbatim words giving the end date")
    value_quote: str = Field(default="", description="Verbatim words giving the contract value")


class SowExtract(BaseModel):
    items: list[SowItem]
