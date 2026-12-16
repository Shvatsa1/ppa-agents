"""Notes to accounts: split a line on the face of the statements into its constituents (deterministic).

A Schedule III face shows e.g. "Other current liabilities ... Note 12 ... 410". Note 12 lists what is
inside (statutory dues, salary payable, expenses payable, advances from customers). GT's FSA has rows for
several of those, so the Data Entry agent uses the note lines instead of the face total, but only when the
note lines add up to the face amount (checked here, in Python). The model never adds anything up.

Finding notes: tables classified "notes" (a sheet named Notes/Schedules, or a table whose headings are
"Note 12 ..."). Rows are grouped by the heading they sit under. Linking a note to a face line: by note
number (a "Note" column or "(Note 12)" in the label), else by the note's title matching the face label.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from rapidfuzz import fuzz

from ppa.intake import mapper
from ppa.intake.reconcile import TOTAL_LABEL
from ppa.intake.tables import SourceRow, SourceTable

HEADING = re.compile(r"^\s*(?:note|schedule)?\s*(?:no\.?\s*)?(\d{1,2}(?:\.\d{1,2}){0,3})\s*[:.)\-–]?\s+(\S.*)$", re.I)
EXPLICIT = re.compile(r"^\s*(?:note|schedule)\s*(?:no\.?\s*)?\d", re.I)
NOTES_NAME = re.compile(r"\b(notes?|schedules?)\b", re.I)


@dataclass
class NoteBlock:
    table: SourceTable
    heading: str
    number: str | None
    title: str
    lines: list[SourceRow] = field(default_factory=list)
    total: SourceRow | None = None

    @property
    def ref(self) -> str:
        return f"Note {self.number}" if self.number else f"note '{self.title}'"


def parse_heading(h: str) -> tuple[str | None, str]:
    m = HEADING.match(h or "")
    if m:
        return m.group(1), m.group(2).strip(" :-–")
    return None, (h or "").strip()


def looks_like_notes(t: SourceTable) -> bool:
    if NOTES_NAME.search(t.sheet or "") or re.search(r"notes to (the )?(financial statements|accounts)", t.title or "", re.I):
        return True
    explicit = {r.heading for r in t.rows if EXPLICIT.match(r.heading or "")}
    return len(explicit) >= 2


def blocks(tables: list[SourceTable]) -> list[NoteBlock]:
    """Note blocks: the lines of one note heading up to each total row. A note often holds several
    breakdowns, each closed by its own total (non-current, then current; or one per face line), and a total
    may close several earlier breakdowns at once ('Total non-current investments' after four sub-totals).
    A total takes the run of lines, and of the breakdowns just before it, that adds up to it (in code);
    a total row is never one of the lines. A heading's last row that equals the sum of the rows above it is
    its total even when it is not labelled 'Total'."""
    out: list[NoteBlock] = []
    for t in tables:
        groups: list[list[SourceRow]] = []
        for row in t.rows:
            if not groups or row.heading != groups[-1][0].heading:
                groups.append([])
            groups[-1].append(row)
        for rows in groups:
            num, title = parse_heading(rows[0].heading)
            out.extend(_split_at_totals(t, rows, num, title))
    return [b for b in out if len(b.lines) >= 2 and (b.number or b.title)]


def _rounding(rows: list[SourceRow]) -> float:
    """Half a unit of the last decimal the figures are printed to (0.5 for whole numbers, 0.005 for two
    decimals): the most a correctly added total can differ from its lines."""
    places = 0
    for r in rows:
        for v in r.values.values():
            if v is not None:
                txt = f"{abs(v):.6f}".rstrip("0")
                places = max(places, len(txt.split(".")[1]) if "." in txt else 0)
    return 0.5 * 10 ** -min(places, 6)


def _adds_up(lines: list[SourceRow], total: SourceRow, strict: bool = False) -> bool:
    """The lines add up to the total in every year it has. Labelled totals get rounding per line (a
    total of rounded lines can be off by a unit or two); an unlabelled row is taken for a total only when
    it is exact to its printed precision and at least two of the lines it closes are not zero."""
    ps = [p for p, v in total.values.items() if v is not None]
    if not ps or not lines:
        return False
    tol = _rounding(lines + [total]) * (1 if strict else max(1, len(lines)))
    for p in ps:
        vals = [r.values.get(p) for r in lines]
        if any(v is None for v in vals) or abs(sum(vals) - total.values[p]) > tol + 1e-9 * abs(total.values[p]):
            return False
    if strict and not any(sum(1 for r in lines if r.values.get(p)) >= 2 for p in ps):
        return False
    return True


def _split_at_totals(t: SourceTable, rows: list[SourceRow], num, title) -> list[NoteBlock]:
    if rows and not any(TOTAL_LABEL.match(r.label) for r in rows) and len(rows) >= 3 and _adds_up(rows[:-1], rows[-1], True):
        return [NoteBlock(table=t, heading=rows[0].heading, number=num, title=title, lines=rows[:-1], total=rows[-1])]
    done: list[NoteBlock] = []           # closed breakdowns not yet inside a larger total, most recent last
    found: list[NoteBlock] = []          # every breakdown, the parts of a larger total included
    cur: list[SourceRow] = []
    for row in rows:
        # a total is a row labelled so, or one that equals the sum of the lines since the last total
        if not TOTAL_LABEL.match(row.label) and not (len(cur) >= 2 and _adds_up(cur, row, strict=True)):
            cur.append(row)
            continue
        lines = None
        for k in range(0, len(done) + 1):        # this run alone, then with the breakdowns just before it
            cand = [ln for b in done[len(done) - k:] for ln in b.lines] + cur
            if _adds_up(cand, row):
                lines, done = cand, done[:len(done) - k]
                break
        if lines is None:
            lines = cur
        b = NoteBlock(table=t, heading=row.heading, number=num, title=title, lines=lines, total=row)
        done.append(b)
        found.append(b)
        cur = []
    if cur:
        found.append(NoteBlock(table=t, heading=rows[0].heading, number=num, title=title, lines=cur))
    return found


def link(face_tables: list[SourceTable], note_blocks: list[NoteBlock]) -> dict[str, NoteBlock]:
    """face row key -> the note block that breaks it down. By note number (a "Note" column or "(Note 12)"
    in the label), else by the note's title matching the face label. Where one note holds several
    breakdowns (non-current and current), the one whose total equals the face amount is used; with none
    equal, a note with a single breakdown is still linked (and flagged when it does not add up)."""
    by_num: dict[str, list[NoteBlock]] = {}
    for b in note_blocks:
        if b.number:
            by_num.setdefault(b.number, []).append(b)
    out: dict[str, NoteBlock] = {}
    used: set[int] = set()
    face_files = {t.file for t in face_tables}
    for t in face_tables:
        for row in t.rows:
            if row.note and not re.fullmatch(r"\d{1,2}(?:\.\d{1,2}){0,3}", row.note.strip()):
                continue      # "6 (ii)" / "3 & 32": only part of a note, or several notes; keep the face amount
            explicit = bool(row.note and re.fullmatch(r"\d{1,2}(?:\.\d{1,2}){0,3}", row.note.strip()))
            cands = by_num.get((row.note or "").strip(), [])
            if not cands and not explicit:
                n = mapper.normalise_label(row.label)
                cands = [b for b in note_blocks if n and (mapper.normalise_label(b.title) == n or
                         fuzz.token_sort_ratio(mapper.normalise_label(b.title), n) >= 92)]
            if explicit and not cands:
                continue
            cands = [b for b in cands if id(b) not in used]
            cands = [b for b in cands if b.total] or cands     # the note's main table ends in its total
            same_file = [b for b in cands if b.table.file == t.file]   # a note explains its own document
            if not same_file:
                # notes filed separately from the statements: only a note whose total is this very amount.
                # A note inside another set of statements (next year's annual report) explains those
                # statements, even where its comparative column equals this one: it is never borrowed.
                equal = [b for b in cands if b.table.file not in face_files and _same_amount(b, row)]
                if equal:
                    out[row.key] = equal[0]
                    used.add(id(equal[0]))
                continue
            equal = [b for b in same_file if _same_amount(b, row)]
            if equal:
                b = equal[0]
            elif len({(b.table.file, b.heading) for b in same_file}) == 1 and len(same_file) == 1:
                b = same_file[0]
            else:
                continue
            out[row.key] = b
            used.add(id(b))
    return out


def _same_amount(b: NoteBlock, row: SourceRow) -> bool:
    """The block's total (else the sum of its lines) equals the face amount in every shared year, up to
    rounding (half a unit). Signs are ignored: a note may print a deduction as a positive number."""
    common = [p for p, v in row.values.items() if v is not None]
    if not common:
        return False
    hits = 0
    for p in common:
        if b.total is not None and b.total.values.get(p) is not None:
            amt = b.total.values[p]
        else:
            vals = [ln.values.get(p) for ln in b.lines]
            if any(v is None for v in vals):
                continue
            amt = sum(vals)
        if abs(abs(amt) - abs(row.values[p])) > 0.5:
            return False
        hits += 1
    return hits > 0
