"""Split each order-book amount into the stub, after it, and before the valuation date.

Figures stay in the sheet's own numbers. The caller converts units. An amount with no
period stays undated until the consultant gives a share, unless the row itself has start
and end dates.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from ppa.agents.customer_contracts.periods import Allocation, DateSpan, allocate
from ppa.agents.customer_contracts.read_table import DataRow, OrderTable, total_mismatches


@dataclass
class Piece:
    customer: str
    sow: str
    period: str
    source_amount: float
    allocation: Allocation
    cell: str
    file: str
    sheet: str
    row: int
    flags: list[str] = field(default_factory=list)
    start: date | None = None
    end: date | None = None

    @property
    def undated(self) -> bool:
        return self.allocation.kind == "undated"


@dataclass
class Split:
    pieces: list[Piece] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    mismatches: list[dict] = field(default_factory=list)

    def source_sum(self, part: str) -> float:
        total = 0.0
        for piece in self.pieces:
            if piece.undated:
                continue
            total += getattr(piece.allocation, part)
        return total

    @property
    def undated_source(self) -> float:
        return sum(p.source_amount for p in self.pieces if p.undated)


def _column_map(table: OrderTable) -> dict[str, object]:
    return {c.header or c.letter: c for c in table.value_columns()}


def use_lone_total(table: OrderTable) -> OrderTable:
    """A sheet with a total and no customer rows: the total is the order book, not a failed sum."""
    if table.rows or not table.totals:
        return table
    total = table.totals[0]
    amounts = {k: v for k, v in total.amounts.items() if k != "Total"}
    if not amounts and "Total" in total.amounts:
        amounts = {"Total": total.amounts["Total"]}
    if not amounts:
        return table
    table.rows.append(DataRow(row=total.row, customer=total.label, amounts=amounts))
    table.totals = []
    return table


def split_table(table: OrderTable, stub: DateSpan, fraction: float | None = None) -> Split:
    """`fraction` is the share of an undated amount that falls in the stub. None leaves it undated."""
    columns = _column_map(table)
    pieces: list[Piece] = []
    assumptions: list[str] = []
    seen_assumption: set[str] = set()
    for row in table.rows:
        ended = bool(row.end and row.end < stub.start)
        for period, amount in row.amounts.items():
            col = columns.get(period)
            alloc, flag = _one(amount, col, row, stub, fraction)
            flags = []
            if ended:
                flags.append("ends before the valuation date")
            if flag and flag not in seen_assumption:
                seen_assumption.add(flag)
                assumptions.append(flag)
            pieces.append(Piece(
                customer=row.customer, sow=row.sow, period=period, source_amount=amount,
                allocation=alloc, cell=row.cells.get(period, ""), file=table.file, sheet=table.sheet,
                row=row.row, flags=flags, start=row.start, end=row.end))
    return Split(pieces, assumptions, total_mismatches(table))


def _one(amount: float, col, row, stub: DateSpan, fraction: float | None) -> tuple[Allocation, str | None]:
    if col is not None and col.period_kind == "stub":
        return allocate(amount, None, stub, header_is_stub=True), None
    if col is not None and col.span is not None:
        alloc = allocate(amount, col.span, stub)
        return alloc, alloc.assumption
    if row.start and row.end and row.end >= row.start:
        alloc = allocate(amount, DateSpan(row.start, row.end), stub)
        note = alloc.assumption
        if note:
            note = f"{row.customer}: {note}"
        elif alloc.kind == "straddle":
            note = alloc.assumption
        return alloc, note
    if fraction is not None:
        stub_part = amount * fraction
        beyond = amount - stub_part
        kind = "inside" if fraction == 1 else "straddle"
        assumption = None if fraction == 1 else f"Consultant's share of an undated amount in the stub: {fraction:.0%}."
        return Allocation(stub_part, beyond, 0.0, kind, assumption), assumption
    return Allocation(0.0, 0.0, 0.0, "undated", None), None


def apply_fraction(split: Split, fraction: float) -> Split:
    """Re-split undated pieces with a consultant's share. Dated pieces are unchanged."""
    pieces = []
    assumptions = list(split.assumptions)
    note = None if fraction == 1 else f"Consultant's share of an undated amount in the stub: {fraction:.0%}."
    if note and note not in assumptions:
        assumptions.append(note)
    for piece in split.pieces:
        if not piece.undated:
            pieces.append(piece)
            continue
        stub_part = piece.source_amount * fraction
        alloc = Allocation(stub_part, piece.source_amount - stub_part, 0.0,
                           "inside" if fraction == 1 else "straddle", note)
        pieces.append(Piece(
            piece.customer, piece.sow, piece.period, piece.source_amount, alloc, piece.cell,
            piece.file, piece.sheet, piece.row, list(piece.flags), piece.start, piece.end))
    return Split(pieces, assumptions, split.mismatches)
