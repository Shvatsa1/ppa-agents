"""Structured output for the SPA reader. Amounts come back as the words in the document; Python
parses and adds them (the model never does arithmetic)."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class Cite(BaseModel):
    clause: str | None = Field(None, description="Clause number as printed, e.g. '3.2' or 'Schedule 3'")
    page: int | None = Field(None, description="Page number from the [p.N] markers")
    quote: str = Field(..., max_length=220, description="Short verbatim snippet copied exactly from the text")


class DateItem(BaseModel):
    iso: str | None = Field(None, description="YYYY-MM-DD, only if the document states a specific date")
    cite: Cite


class Component(BaseModel):
    type: Literal["cash_at_close", "deferred", "contingent_earnout", "equity_issued", "seller_note",
                  "escrow_holdback", "other"]
    description: str = Field(..., max_length=160)
    amount_text: str | None = Field(None, max_length=120,
                                    description="The amount exactly as written, e.g. 'INR 1,250,000,000'")
    amount_is_maximum: bool = Field(False, description="True if the amount is a cap ('up to'), e.g. an earn-out")
    part_of_component: str | None = Field(None, description="For escrow/holdback carved out of another "
                                          "payment, that payment's type (e.g. 'cash_at_close'); else null")
    timing: str | None = Field(None, max_length=160)
    due_date: DateItem | None = Field(None, description="Payment date, only if a specific date is stated")
    conditions: str | None = Field(None, max_length=300)
    cite: Cite


class Adjustment(BaseModel):
    kind: Literal["working_capital", "net_debt", "cash", "leakage", "other"]
    description: str = Field(..., max_length=240)
    cite: Cite


class NonCompete(BaseModel):
    who: str = Field(..., max_length=160)
    duration_text: str | None = Field(None, max_length=60, description="As written, e.g. 'three (3) years'")
    scope: str | None = Field(None, max_length=200)
    cite: Cite


class EarnOutTerms(BaseModel):
    metric: str | None = Field(None, max_length=160, description="As defined, e.g. 'Revenue' or 'EBITDA as defined in clause 1.1'")
    periods: str | None = Field(None, max_length=200, description="Measurement period(s) as written")
    thresholds_text: str | None = Field(None, max_length=300, description="Targets / thresholds as written")
    payout_formula_text: str | None = Field(None, max_length=400, description="How the payment is worked out, as written")
    cap_text: str | None = Field(None, max_length=120, description="Maximum payable, as written")
    payment_dates_text: str | None = Field(None, max_length=200)
    cite: Cite


class ShareConsideration(BaseModel):
    issuer: str | None = Field(None, max_length=160)
    number_of_shares_text: str | None = Field(None, max_length=120, description="As written")
    issue_price_text: str | None = Field(None, max_length=120, description="Price per share as written")
    cite: Cite


class TextTerm(BaseModel):
    description: str = Field(..., max_length=300)
    amount_text: str | None = Field(None, max_length=120, description="Amount exactly as written, if any")
    cite: Cite


class Indemnity(BaseModel):
    matter: str = Field(..., max_length=240, description="The specific liability covered, e.g. a tax demand")
    amount_text: str | None = Field(None, max_length=120, description="Cap, escrow or holdback amount as written")
    cite: Cite


class SpaExtraction(BaseModel):
    buyer: str | None = None
    sellers: list[str] = []
    target: str | None = None
    signing_date: DateItem | None = None
    closing_date: DateItem | None = None
    pct_acquired_text: str | None = Field(None, description="As written, e.g. '100%'")
    pct_cite: Cite | None = None
    price_mechanism: Literal["completion_accounts", "locked_box", "fixed"] | None = None
    components: list[Component] = []
    adjustments: list[Adjustment] = []
    non_compete: list[NonCompete] = []
    # Added for PPA inputs (all optional; amounts stay as written, Python parses them)
    deal_structure: Literal["share_purchase", "share_subscription", "business_transfer_slump_sale",
                            "asset_purchase", "merger", "other"] | None = None
    structure_cite: Cite | None = None
    currency_text: str | None = Field(None, max_length=40,
                                      description="Currency the price is stated in, as written, e.g. 'INR', 'US$'")
    currency_cite: Cite | None = None
    earn_out_terms: list[EarnOutTerms] = []
    working_capital_peg_text: str | None = Field(None, max_length=200,
                                                 description="Target / normalised working capital, as written")
    peg_cite: Cite | None = None
    transaction_costs: list[TextTerm] = Field([], description="Who bears deal costs and any stated amounts")
    share_consideration: list[ShareConsideration] = []
    pre_existing_relationships: list[TextTerm] = Field(
        [], description="Settlement of existing contracts or balances between buyer and target")
    specific_indemnities: list[Indemnity] = []
    governing_law: str | None = Field(None, max_length=80)
    law_cite: Cite | None = None
    open_points: list[str] = Field([], description="Ambiguities a valuer must resolve (max 5)")
