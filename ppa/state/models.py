"""Deal state: the single contract between agents (CLAUDE.md section 5).

Agents never call each other. Each reads the sections it depends on and returns updates to its
own `writes` paths only. Sections not needed in Sprint 1 are kept as open dicts so later agents
can be added without migrating saved state.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")

Status = Literal["filled", "suggested", "pending", "needs_answer", "overridden"]
Confidence = Literal["high", "medium", "low"]
AgentRunStatus = Literal["not_run", "queued", "running", "done", "blocked", "error", "not_built"]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SourceRef(BaseModel):
    multiplier: float | None = None
    file: str
    sheet: str | None = None
    cell: str | None = None
    page: int | None = None
    clause: str | None = None
    quote: str | None = Field(default=None, max_length=200)


class Val(BaseModel, Generic[T]):
    value: T | None = None
    unit: str | None = None
    currency: str | None = None
    period: str | None = None
    sources: list[SourceRef] = []
    confidence: Confidence = "medium"
    status: Status = "pending"
    set_by: str
    reasoning: str | None = None


class Question(BaseModel):
    id: str
    agent: str
    field_path: str
    text: str                                    # may use simple Markdown (bold, lists, pipe tables)
    title: str | None = None                     # one-line summary shown above the text
    blocking: bool = False
    options: list[str] | None = None
    answer: str | None = None
    answered_by: str | None = None
    created_at: str = Field(default_factory=now_iso)
    detail: dict | None = None           # structured figures a screen lays out as a table (e.g. two names by year)


class DealMeta(BaseModel):
    id: str
    name: str
    target: str = ""
    acquirer: str = ""
    standard: Literal["ASC805", "IFRS3", "INDAS103"] = "INDAS103"
    currency: str = "INR"
    base_unit: str = "INR_mn"
    valuation_date: str | None = None
    fiscal_year_end: str | None = None          # "MM-DD"; no default. Required before customer contracts.
    client: str = ""
    # Filled from the SPA when the analyst left them empty (see SpaReaderAgent._deal_fields).
    sellers: str = ""
    pct_acquired: float | None = None
    deal_structure: str | None = None
    # field name -> agent that filled it. An agent may update a field only while it is listed here as
    # that agent's; a value typed by the analyst is never listed, so it is never overwritten.
    prefilled: dict[str, str] = {}
    created_at: str = Field(default_factory=now_iso)


class SheetProfile(BaseModel):
    name: str
    hidden: bool = False
    used_range: str | None = None
    classification: str | None = None          # pnl | bs | cashflow | projections | ...
    classification_confidence: Confidence | None = None
    classification_overridden: bool = False
    unit_hint: str | None = None
    period_axis: Literal["columns", "rows"] | None = None
    periods: list[str] = []


class FileRecord(BaseModel):
    name: str                                   # stored file name under the deal's upload folder
    original_name: str
    kind: Literal["excel", "csv", "pdf", "word", "html", "other"]
    size_bytes: int
    uploaded_at: str = Field(default_factory=now_iso)
    # client_data: financials, projections, customer list, order book, headcount, fixed asset register
    # spa: the share purchase agreement · deal_doc: funds flow, closing statement, disclosure letter
    # market_data: Capital IQ / Bloomberg peer export, Rf / ERP / size premium / CRP tables
    # customer_list: customer-wise revenue by year (Customer Attrition & Relationships agent)
    role: Literal["client_data", "customer_list", "template", "spa", "deal_doc", "market_data", "other",
                  "order_book", "headcount", "tax_report", "model", "business_profile"] = "client_data"
    sheets: list[SheetProfile] = []
    pages: int | None = None
    profile_error: str | None = None
    # What the file is, from its contents (ppa/intake/about.py). `held`: no agent reads it until the user confirms.
    role_set_by: Literal["user", "model"] | None = None
    read_status: Literal["read", "failed"] | None = None
    held: bool = False
    suggested_role: str | None = None
    also: list[str] = []                        # further roles it serves: an offer letter with the target's accounts
    file_kind: str | None = None
    reason: str | None = None
    helps_with: str | None = None
    fs_version: int = 1
    superseded_by: str | None = None

    @property
    def uses(self) -> set[str]:
        """Every role an agent may read this file for."""
        return {self.role, *self.also}


class MappingDecision(BaseModel):
    id: str
    source: SourceRef
    source_label: str
    fsa_id: str | None                          # None = unmapped; "ignore" = deliberately skipped
    method: Literal["client_memory", "synonym", "schedule_iii", "fuzzy", "llm", "user", "none"]
    confidence: Confidence
    reasoning: str | None = None
    status: Status = "suggested"
    statement: str | None = None                # pnl | bs
    is_subtotal: bool = False                   # source row is a total (used for checks, not input)
    sample: str | None = None                   # e.g. "FY24A 1,204.5 (₹ lakh)"


class CheckResult(BaseModel):
    id: str
    name: str
    statement: str | None = None
    period: str | None = None
    status: Literal["pass", "fail", "warn"]
    expected: float | None = None
    actual: float | None = None
    diff: float | None = None
    message: str = ""
    source: SourceRef | None = None             # the client's printed total, where the check is about one


class Financials(BaseModel):
    # line-item id -> period label -> Val[float], in the deal's base unit, GT sign convention
    historicals: dict[str, dict[str, Val[float]]] = {}
    projections: dict[str, dict[str, Val[float]]] = {}
    periods_actual: list[str] = []
    periods_estimate: list[str] = []
    unit: str | None = None                     # base unit the values are stored in
    checks: list[CheckResult] = []
    tables: list[dict[str, Any]] = []           # summary of every source table read
    note_splits: list[dict[str, Any]] = []      # face lines broken down from the notes to accounts
    segment_labels: dict[str, str] = {}         # revenue segment id -> the client's revenue stream name
    master_rows: list[dict[str, Any]] = []      # Master Data sheet: every client line, its FSA line, figures
    # what the workbook needs to link back to the client's files (ppa/excel/client_sheets.py)
    client_totals: dict[str, dict[str, Any]] = {}       # subtotal id -> period -> the client's own total's cell
    source_tables: list[dict[str, Any]] = []    # every table read: file, sheet or page, unit, years
    source_files: list[str] = []                # stored names of the client files the last run read
    before_edits: dict[str, Any] = {}           # "fsa id|period" -> the agent's figure under an analyst edit
    statement_tables: list[dict[str, Any]] = []
    note_gaps: list[dict[str, Any]] = []
    tallies: list[dict[str, Any]] = []
    closing_balance_sheet: dict[str, Any] | None = None
    ytd_pnl: dict[str, Any] | None = None             # the part-year P&L placed in GT's YTD column: its date


class FigureEdit(BaseModel):
    """A figure the analyst typed over in the workbook preview (see ppa/state/edits.py)."""
    id: str = Field(default_factory=lambda: uuid.uuid4().hex[:10])
    fsa_id: str
    period: str
    line: str | None = None                     # normalised client line; None = the FSA cell as a whole
    line_label: str | None = None
    value: float
    original: float | None = None               # what the workbook showed before
    typed_over: float | None = None             # what it showed when the analyst typed (or last confirmed) it
    reason: str
    by: str = "user:analyst"
    at: str = Field(default_factory=now_iso)
    applied: bool = True                        # False: the client line no longer feeds this FSA line


class CheckAcceptance(BaseModel):
    """A failed check the analyst accepted with a reason (see ppa/state/issues.py)."""
    key: str
    title: str = ""
    reason: str
    gaps: dict[str, float] = {}                 # period -> the gap that was accepted; a different gap is open again
    by: str = "user:analyst"
    at: str = Field(default_factory=now_iso)


class ConsiderationItem(BaseModel):
    type: Literal["cash_at_close", "deferred", "contingent_earnout", "equity_issued",
                  "seller_note", "escrow_holdback", "other"]
    description: str = ""
    amount: Val[float]
    timing: str | None = None
    due_date: Val[str] | None = None            # stated payment date, if the document gives one
    conditions: str | None = None
    needs_fair_value: bool = False


class Consideration(BaseModel):
    price_mechanism: Literal["completion_accounts", "locked_box", "fixed"] | None = None
    items: list[ConsiderationItem] = []
    total_excl_contingent: Val[float] | None = None   # computed in Python, never by the model
    contingent_max: Val[float] | None = None          # face value of earn-outs; NOT fair value
    parties: dict[str, str] = {}                       # buyer, seller(s), target
    signing_date: Val[str] | None = None
    closing_date: Val[str] | None = None
    pct_acquired: Val[float] | None = None
    adjustments: list[dict[str, Any]] = []             # net debt, working capital, leakage
    non_compete: dict[str, Any] | None = None
    # PPA inputs from the SPA; each entry carries verified + source like adjustments
    deal_structure: Val[str] | None = None
    currency: Val[str] | None = None
    earn_out_terms: list[dict[str, Any]] = []
    working_capital_peg: dict[str, Any] | None = None
    transaction_costs: list[dict[str, Any]] = []
    share_consideration: list[dict[str, Any]] = []
    pre_existing_relationships: list[dict[str, Any]] = []
    specific_indemnities: list[dict[str, Any]] = []
    governing_law: Val[str] | None = None
    source_file: str | None = None
    source_files: list[str] = []                       # SPA first, then any deal documents read
    terms: dict[str, Any] = {}


class AgentState(BaseModel):
    status: AgentRunStatus = "not_run"
    last_run: str | None = None
    started: str | None = None       # when its last run began: with last_run, how long it took
    notes: list[str] = []
    error: str | None = None


class RunEvent(BaseModel):
    ts: str = Field(default_factory=now_iso)
    kind: Literal["run_start", "run_end", "agent_start", "agent_end", "agent_blocked",
                  "agent_error", "llm_call", "upload", "answer", "override", "info"]
    agent: str | None = None
    message: str = ""
    data: dict[str, Any] = {}


class DealState(BaseModel):
    deal: DealMeta
    files: list[FileRecord] = []
    financials: Financials = Financials()
    mapping_log: list[MappingDecision] = []
    # inventory of non-financial client sheets (customer list, order book, headcount, fixed asset register)
    supporting: dict[str, Any] = {}
    consideration: Consideration = Consideration()
    # fair value of consideration: PV of deferred / holdbacks, earn-out fair value, total at fair value
    consideration_fv: dict[str, Any] = {}
    identification: dict[str, Any] = {}
    fair_value: dict[str, Any] = {}
    comparables: dict[str, Any] = {}
    wacc: dict[str, Any] = {}
    dcf: dict[str, Any] = {}
    intangibles: dict[str, Any] = {}
    assembly: dict[str, Any] = {}
    questions: list[Question] = []
    figure_edits: list[FigureEdit] = []         # figures typed over by the analyst, with reasons
    accepted_checks: list[CheckAcceptance] = [] # failed checks accepted by the analyst, with reasons
    agents: dict[str, AgentState] = {}
    # The run log is not part of the state: it is the append-only events.jsonl beside it (store.run_log), so
    # the state stays small enough to checkpoint. Older state files that still carry `run_log` load fine:
    # unknown keys are ignored.
    output_workbook: str | None = None          # path relative to the deal's run folder
    output_report: dict[str, Any] = {}          # what the writer did (cells written, placeholders, skips)
