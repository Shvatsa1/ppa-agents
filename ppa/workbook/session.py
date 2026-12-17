"""One case's workbook in memory: the base file, the edits in force, and every result."""
from __future__ import annotations

import re
import time
import uuid
from collections import OrderedDict
from datetime import date, datetime

from openpyxl import load_workbook
from openpyxl.formula.tokenizer import Token, Tokenizer
from openpyxl.formula.translate import Translator
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries

from ppa.excel import attrition_cr, calc, cells, contributions, links, look
from ppa.excel.ownership import OWNERSHIP
from ppa.workbook import rows, store

MASTER = "Master Data"
MASTER_FIRST = 7
FSA = ("FSA-PL", "FSA -BS")
FSA_FIRST = cells.row("fsa.first_line")                # in GT's template; a case's edits move it
RATE_TABLES = ("Rf_US", "ERP", "Size Premium", "CRP", "IRP")
IRR = ("Inputs_v2", *coordinate_to_tuple(cells.cell("dcf.irr")))     # in GT's template
_FSA_FIRST_COL, _, _FSA_LAST_COL, _ = range_boundaries(cells.cell("fsa_pl.statement"))
ERRORS = {"#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!", "#UNSETTLED!"}


class EditRefused(ValueError):
    """The message is shown to the person editing."""


def is_client(sheet: str) -> bool:
    return bool(re.match(r"FS_v\d+ |Client |Src - ", sheet))


def is_formula(value) -> bool:
    return isinstance(value, str) and value.startswith("=")


def to_json(value):
    if isinstance(value, datetime):
        return {"date": value.date().isoformat()}
    if isinstance(value, date):
        return {"date": value.isoformat()}
    return value


def from_json(value):
    return datetime.fromisoformat(value["date"]) if isinstance(value, dict) else value


DATES = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%Y", "%d %b %Y", "%d %B %Y", "%d-%b-%y", "%d/%m/%y")


def parse(value, cell, formulas: bool = False):
    """What a person typed, as a cell value: 1,234 · (1,234) · 1.5% · 30-Sep-2026 · text where text belongs."""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text:
        return None
    if text.startswith("="):
        if not formulas:
            raise EditRefused("Formulas can be typed only in rows you added.")
        return text
    number = text.replace(",", "").replace("₹", "").replace(" ", "")
    negative = number.startswith("(") and number.endswith(")")
    number = number[1:-1] if negative else number
    percent = number.endswith("%")
    if re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", number.rstrip("%")):
        n = float(number.rstrip("%")) * (-1 if negative else 1)
        if percent or "%" in (cell.number_format or ""):
            n = round(n / 100, 12) if percent or abs(n) >= 1 else n     # 15, 15% and 0.15 are all 15%
        return int(n) if n == int(n) and abs(n) < 1e15 else n
    for pattern in DATES:
        try:
            return datetime.strptime(text, pattern)
        except ValueError:
            continue
    if isinstance(cell.value, (int, float, datetime, date)) or (cell.value is None and not formulas):
        raise EditRefused("Type a number, a percentage or a date.")
    return text


class Case:
    def __init__(self, deal_id: str, base=None, records: list[dict] | None = None):
        self.deal_id = deal_id
        self.wb = load_workbook(base or store.folder(deal_id) / "base.xlsx")
        look.dress(self.wb)
        links.read_wacc_us(self.wb)
        self.last_customer = 10 + attrition_cr.detect_layout(self.wb["Attrition"])[0] if "Attrition" in self.wb.sheetnames else 0
        self.top_n_row = attrition_cr.top_n_row(self.wb["Attrition"]) if "Attrition" in self.wb.sheetnames else None
        self.inputs = store.read(deal_id, "base_inputs.json", {}) or {}
        self.records = store.log(deal_id) if records is None else records
        self.first: dict[int, tuple] = {}              # id(cell) -> (cell, value in the base, edit that changed it)
        self.added: dict[str, set[int]] = {}
        self.moves: dict[str, list[tuple[int, int]]] = {}
        self.added_cols: dict[str, set[int]] = {}
        self.col_moves: dict[str, list[tuple[int, int]]] = {}
        self.before: dict[str, tuple] = {}             # edit id -> (cell, value, number format) for a quick undo
        self.taken = 0                                 # agents whose cells arrived since the file was opened
        self.unplaced: list[dict] = []                 # edits whose line is no longer in the workbook
        self.in_template: dict[str, str | None] = {}   # edit id -> the cell's address in GT's template (None: added)
        # what a deleted row or column held, by its place in GT's template:
        # (sheet, "row", template row) -> {template column letter: {"label", "value"}}, and the same for columns
        self.deleted: dict[tuple, dict[str, dict]] = {}
        for op in store.effective(self.records)[0]:
            try:
                self._apply(op)
            except (EditRefused, rows.RowsInUse, KeyError):
                self.unplaced.append(op)
        self._recalculate_all()

    @property
    def count(self) -> int:
        return len(self.records)

    # ------------------------------------------------------------------------------------------ calculation
    def _recalculate_all(self) -> None:
        keys = [(ws.title, r, c) for ws in self.wb for (r, c), x in ws._cells.items() if is_formula(x.value)]
        self.tokens: dict = {}
        engine = self._engine()
        self.reads = calc._formula_dependencies(self.wb, keys, engine)
        self._index()
        self.results = calc._recalculate(self.wb, None, None, self.reads, engine)

    def _engine(self):
        engine = calc.Calc(self.wb)
        engine.formula_tokens = self.tokens
        return engine

    def _index(self) -> None:
        self.read_by: dict[tuple, set] = {}
        for key, refs in self.reads.items():
            for ref in refs:
                self.read_by.setdefault(ref, set()).add(key)

    def dependents(self, start) -> set[tuple]:
        found, todo = set(), list(start)
        while todo:
            for key in self.read_by.get(todo.pop(), ()):
                if key not in found:
                    found.add(key)
                    todo.append(key)
        return found

    def _recalculate_from(self, changed: set[tuple]) -> set[tuple]:
        for key in changed:                            # a typed figure may replace a link, or the other way round
            value = self.wb[key[0]].cell(key[1], key[2]).value
            for ref in self.reads.pop(key, ()):
                self.read_by.get(ref, set()).discard(key)
            if is_formula(value):
                self.reads.update(calc._formula_dependencies(self.wb, [key], self._engine()))
                for ref in self.reads[key]:
                    self.read_by.setdefault(ref, set()).add(key)
            else:
                self.results.values.pop(key, None)
        touched = self.dependents(changed) | {k for k in changed if k in self.reads}
        old = {k: self.results.values.get(k) for k in touched}
        self.results = calc._recalculate(self.wb, self.results, touched, self.reads, self._engine())
        return {k for k in touched if self.results.values.get(k) != old[k]} | changed

    def value(self, sheet: str, row: int, col: int):
        """The figure a cell shows."""
        cell = self.wb[sheet]._cells.get((row, col))
        raw = cell.value if cell is not None else None
        if not is_formula(raw):
            return raw
        got = self.results.values.get((sheet, row, col))
        return 0 if got is None else got

    # ------------------------------------------------------------------------------------------ addresses
    def at(self, name: str) -> tuple[str, int, int]:
        """(sheet, row, column) in this case of a cell named in template_cells.yaml. Raises cells.Gone when
        the analyst deleted its row or column."""
        sheet, a1 = cells.ref(name)
        return (sheet, *cells.at(sheet, a1, self))

    def base_row(self, sheet: str, row: int) -> int | None:
        """The row in GT's original layout, or None for an added row."""
        for at, n in reversed(self.moves.get(sheet, [])):
            if n > 0 and at <= row < at + n:
                return None
            if row >= at:
                row -= n
        return row

    def base_col(self, sheet: str, col: int) -> int | None:
        """The column in GT's original layout, or None for an added column."""
        for at, n in reversed(self.col_moves.get(sheet, [])):
            if n > 0 and at <= col < at + n:
                return None
            if col >= at:
                col -= n
        return col

    def _locate(self, op: dict):
        """The cell of a recorded edit. Lines of Master Data are found by what they are, not by row number."""
        ws = self.wb[op["sheet"]]
        key = op.get("line")
        if not key:
            return ws[op["cell"]]
        match = [r for r in range(MASTER_FIRST, ws.max_row + 1) if self.line_key(r) == key["row"]]
        columns = {str(ws.cell(MASTER_FIRST - 1, c).value): c for c in range(1, ws.max_column + 1)}
        if len(match) <= key.get("nth", 0) or key["column"] not in columns:
            raise EditRefused("This line is not in the new file.")
        return ws.cell(match[key.get("nth", 0)], columns[key["column"]])

    def line_key(self, row: int) -> list[str]:
        ws = self.wb[MASTER]
        return [str(ws.cell(row, c).value or "") for c in (2, 3, 4)]

    def _line(self, sheet: str, coord: str) -> dict | None:
        if sheet != MASTER:
            return None
        row, col = coordinate_to_tuple(coord)
        key = self.line_key(row)
        nth = sum(1 for r in range(MASTER_FIRST, row) if self.line_key(r) == key)
        return {"row": key, "column": str(self.wb[MASTER].cell(MASTER_FIRST - 1, col).value), "nth": nth}

    # ------------------------------------------------------------------------------------------ what may be typed
    def label_of(self, sheet: str, row: int, col: int) -> str | None:
        ws = self.wb[sheet]
        for c in range(col - 1, 0, -1):
            cell = ws._cells.get((row, c))
            if cell is not None and isinstance(cell.value, str) and cell.value.strip():
                if not is_formula(cell.value):
                    return cell.value.strip()
                shown = self.value(sheet, row, c)
                if isinstance(shown, str) and shown not in ERRORS:
                    return shown.strip()
        return None

    def is_input(self, sheet: str, row: int, col: int) -> bool:
        if sheet not in self.wb.sheetnames or is_client(sheet):
            return False
        ws = self.wb[sheet]
        cell = ws._cells.get((row, col))
        raw = cell.value if cell is not None else None
        if sheet == MASTER:
            head = ws.cell(MASTER_FIRST - 1, col).value
            return (row >= MASTER_FIRST and ws.cell(row, 1).value is not None and 5 <= col
                    and isinstance(head, str) and head not in ("Source", "Review", "Level"))
        if row in self.added.get(sheet, ()) or col in self.added_cols.get(sheet, ()):
            return True
        if is_formula(raw):
            return False
        base = self.base_row(sheet, row)
        col = self.base_col(sheet, col) or col
        if sheet in FSA:
            return (base is not None and base >= FSA_FIRST and _FSA_FIRST_COL <= col <= _FSA_LAST_COL
                    and bool(self.label_of(sheet, row, 3)) and not isinstance(raw, str))
        if (sheet, f"{get_column_letter(col)}{base}") in OWNERSHIP and (sheet != "Attrition" or base <= self.last_customer):
            return True
        if sheet == "Attrition" and col == 4 and self.top_n_row and base == self.top_n_row:   # N of the gt_top_n rule
            return True
        if isinstance(raw, str):
            return False
        if sheet == "Inputs_v2" and col == 3 and isinstance(ws.cell(row, 2).value, str):
            return True
        return (sheet, row, col) in self.read_by and bool(self.label_of(sheet, row, col))

    def may_override(self, sheet: str, row: int, col: int) -> bool:
        """Any cell of the model can be typed over, with a reason: not the client's own tabs or Master Data."""
        return sheet in self.wb.sheetnames and not is_client(sheet) and sheet != MASTER and not self.is_input(sheet, row, col)

    def rows_allowed(self, sheet: str) -> bool:
        return sheet in self.wb.sheetnames and sheet != MASTER and sheet not in RATE_TABLES and not is_client(sheet)

    # ------------------------------------------------------------------------------------------ applying edits
    def _apply(self, op: dict) -> set[tuple] | None:
        """Change the workbook. Returns the cells changed, or None when rows moved and everything must be redone."""
        kind = op["type"]
        if kind == "set":
            cell = self._locate(op)
            value = from_json(op["value"])
            self.first.setdefault(id(cell), [cell, cell.value, op])[2] = op
            self.in_template[op["id"]] = cells.unshift(cell.parent.title, cell.coordinate, self)
            self.before[op["id"]] = (cell, cell.value, cell.number_format)
            cell.value = value
            if isinstance(value, datetime) and not cell.is_date:
                cell.number_format = "dd-mmm-yyyy"
            elif op.get("percent") and "%" not in cell.number_format:
                cell.number_format = "0.00%"
            return {(cell.parent.title, cell.row, cell.column)}
        sheet = op["sheet"]
        if kind == "insert_rows":
            self._insert(sheet, op["before"], op["count"])
        elif kind == "delete_rows":
            at, n = op["before"], op["count"]
            held = op.get("held") or self._held(sheet, at, n, "row")
            rows.delete_rows(self.wb, sheet, at, n)          # refused (RowsInUse) when a formula reads only these rows
            self._keep_held(op, sheet, "row", held)
            self.moves.setdefault(sheet, []).append((at, -n))
            self.added[sheet] = {r if r < at else r - n for r in self.added.get(sheet, set()) if not at <= r < at + n}
        elif kind == "fsa_line":
            self._add_fsa_line(sheet, op["before"], op["name"])
        elif kind == "insert_cols":
            at, n = op["before"], op["count"]
            rows.insert_columns(self.wb, sheet, at, n)
            self.col_moves.setdefault(sheet, []).append((at, n))
            self.added_cols[sheet] = ({c if c < at else c + n for c in self.added_cols.get(sheet, set())}
                                      | set(range(at, at + n)))
        elif kind == "delete_cols":
            at, n = op["before"], op["count"]
            held = op.get("held") or self._held(sheet, at, n, "col")
            try:
                rows.delete_columns(self.wb, sheet, at, n)
            except rows.RowsInUse as exc:
                raise EditRefused("Another formula uses this column.") from exc
            self._keep_held(op, sheet, "col", held)
            self.col_moves.setdefault(sheet, []).append((at, -n))
            self.added_cols[sheet] = {c if c < at else c - n for c in self.added_cols.get(sheet, set()) if not at <= c < at + n}
        return None

    def _held(self, sheet: str, at: int, n: int, axis: str) -> list[dict]:
        """What the rows (or columns) about to be deleted show, by their place in GT's template. Taken when the
        analyst deletes them, while the figures are calculated, and kept on the edit so a replay shows the same."""
        from ppa.workbook import view
        ws = self.wb[sheet]
        out = []
        for i in range(at, at + n):
            base = self.base_row(sheet, i) if axis == "row" else self.base_col(sheet, i)
            if base is None:
                continue                                   # a row the analyst added: GT's layout never had it
            found = {}
            for (r, c), cell in list(ws._cells.items()):
                if (r if axis == "row" else c) != i:
                    continue
                other = self.base_col(sheet, c) if axis == "row" else self.base_row(sheet, r)
                if other is None:
                    continue
                raw = cell.value
                shown_value = (self.results.values.get((sheet, r, c)) if hasattr(self, "results") else None) \
                    if is_formula(raw) else raw
                found[str(other)] = {"label": self.label_of(sheet, r, c),
                                     "value": view.shown(shown_value, cell.number_format)}
            out.append({"at": base, "cells": found})
        return out

    def _keep_held(self, op: dict, sheet: str, axis: str, held: list[dict]) -> None:
        op["held"] = held
        for line in held:
            self.deleted[(sheet, axis, line["at"])] = line["cells"]

    def held_at(self, sheet: str, gt_cell: str) -> dict | None:
        """{"label", "value"} of a GT cell whose row or column the analyst deleted."""
        row, col = coordinate_to_tuple(gt_cell)
        return ((self.deleted.get((sheet, "row", row)) or {}).get(str(col))
                or (self.deleted.get((sheet, "col", col)) or {}).get(str(row)))

    def _insert(self, sheet: str, at: int, n: int) -> None:
        rows.insert_rows(self.wb, sheet, at, n)
        self.moves.setdefault(sheet, []).append((at, n))
        self.added[sheet] = {r if r < at else r + n for r in self.added.get(sheet, set())} | set(range(at, at + n))

    def _subtotal_span(self, sheet: str, at: int):
        """(first, last) of the block of lines added up that a row inserted at `at` would belong to."""
        ws = self.wb[sheet]
        spans = []
        for (_, col), cell in ws._cells.items():
            if col != 3 or not is_formula(cell.value) or "SUM(" not in cell.value.upper():
                continue
            for t in Tokenizer(cell.value).items:
                if t.subtype == Token.RANGE and ":" in t.value and "!" not in t.value:
                    c1, r1, c2, r2 = range_boundaries(t.value.replace("$", ""))
                    if c1 == c2 == 3 and r1 <= at <= r2 + 1 and r2 > r1:
                        spans.append((r1, r2))
        return min(spans, key=lambda s: s[1] - s[0]) if spans else None

    def _add_fsa_line(self, sheet: str, at: int, name: str) -> None:
        ws = self.wb[sheet]
        names = self.fsa_lines()
        if name.casefold() in {n.casefold() for n in names}:
            raise EditRefused("There is already a line with this name.")
        span = self._subtotal_span(sheet, at)
        if span is None:
            raise EditRefused("Choose a row inside a block of lines that has a total.")
        # the link formula of each linked column, taken from any line that has one
        links = {}
        for (_, col), cell in ws._cells.items():
            if is_formula(cell.value) and cell.value.upper().startswith("=SUMIFS(") and MASTER in cell.value:
                links.setdefault(col, cell.value)
        # inserted just below the last line or above the first, the total would not pick the row up: insert one row
        # inside the block and move the neighbour's line into place
        edge_low, edge_high = at == span[1] + 1, at == span[0]
        self._insert(sheet, at, 1)
        if edge_low or edge_high:
            old = (span[0] + 1, span[1] + 1) if edge_high else span
            new = (at, old[1]) if edge_high else (old[0], at)
            self._stretch(ws, old, new)
        model = at - 1 if at > span[0] else at + 1
        for (row, col), cell in list(ws._cells.items()):
            if row == model and col != 2 and is_formula(cell.value) and not cell.value.upper().startswith("=SUMIFS("):
                refs = [t.value for t in Tokenizer(cell.value).items if t.subtype == Token.RANGE]
                if refs and all(re.fullmatch(r"\$?[A-Z]+\$?%d" % model, r) for r in refs):
                    ws.cell(at, col).value = Translator(cell.value, cell.coordinate).translate_formula(
                        f"{cell.column_letter}{at}")
        ws.cell(at, 2).value = name
        quoted = '"' + name.replace('"', '""') + '"'
        for col, text in links.items():
            tok = Tokenizer(text)
            last = [t for t in tok.items if t.type == Token.OPERAND and t.subtype == Token.TEXT][-1]
            last.value = quoted
            ws.cell(at, col).value = "=" + "".join(t.value for t in tok.items)
        master = self.wb[MASTER] if MASTER in self.wb.sheetnames else None
        for dv in master.data_validations.dataValidation if master is not None else ():
            c1, r1, c2, r2 = range_boundaries(dv.formula1.replace("$", ""))
            master.cell(r2 + 1, c1).value = name
            dv.formula1 = f"${get_column_letter(c1)}${r1}:${get_column_letter(c1)}${r2 + 1}"

    @staticmethod
    def _stretch(ws, old: tuple[int, int], new: tuple[int, int]) -> None:
        for cell in ws._cells.values():
            if not is_formula(cell.value) or "SUM(" not in cell.value.upper():
                continue
            tok, changed = Tokenizer(cell.value), False
            for t in tok.items:
                if t.subtype == Token.RANGE and ":" in t.value and "!" not in t.value:
                    m = re.fullmatch(r"(\$?[A-Z]+\$?)(\d+):(\$?[A-Z]+\$?)(\d+)", t.value)
                    if m and (int(m.group(2)), int(m.group(4))) == old:
                        t.value, changed = f"{m.group(1)}{new[0]}:{m.group(3)}{new[1]}", True
            if changed:
                cell.value = "=" + "".join(t.value for t in tok.items)

    def fsa_lines(self) -> list[str]:
        if MASTER not in self.wb.sheetnames:
            return []
        ws = self.wb[MASTER]
        for dv in ws.data_validations.dataValidation:
            c1, r1, _, r2 = range_boundaries(dv.formula1.replace("$", ""))
            return [str(ws.cell(r, c1).value) for r in range(r1, r2 + 1) if ws.cell(r, c1).value]
        return []

    # ------------------------------------------------------------------------------------------ a person's action
    def act(self, op: dict, user: str) -> set[tuple] | None:
        """Check, apply and record one edit. Returns the changed cells, or None when the sheet must be reloaded."""
        op = {**op, "id": uuid.uuid4().hex[:12], "user": user, "ts": store.now()}
        if op["type"] == "set":
            sheet, coord = op["sheet"], op["cell"]
            if sheet not in self.wb.sheetnames or not re.fullmatch(r"[A-Z]{1,3}\d{1,7}", coord):
                raise EditRefused("This cell is not in the workbook.")
            row, col = coordinate_to_tuple(coord)
            in_added = row in self.added.get(sheet, ()) or col in self.added_cols.get(sheet, ())
            if not self.is_input(sheet, row, col) and not in_added:
                if not self.may_override(sheet, row, col):
                    raise EditRefused("This cell is locked.")
                op["reason"] = re.sub(r"\s+", " ", str(op.get("reason") or "")).strip()[:500]
                if not op["reason"]:
                    raise EditRefused("Give a reason for changing this cell.")
                op["override"] = True
                in_added = True                            # a formula may be typed here
            else:
                op.pop("reason", None)
            cell = self.wb[sheet].cell(row, col)
            if sheet == MASTER and col == 5:
                value = str(op["value"] or "").strip() or None
                exact = {n.casefold(): n for n in self.fsa_lines()}
                if value is not None and value.casefold() not in exact:
                    raise EditRefused("Choose a line from the list.")
                value = exact[value.casefold()] if value else None
            else:
                typed = op["value"]
                value = parse(typed, cell, formulas=in_added or (isinstance(typed, str) and typed.strip().startswith("=")))
                op["percent"] = isinstance(op["value"], str) and op["value"].strip().endswith("%")
                if is_formula(value):
                    self._check_formula(sheet, value)
            if value == cell.value:
                return set()
            op["value"], op["line"] = to_json(value), self._line(sheet, coord)
        elif op["type"] in ("insert_cols", "delete_cols"):
            if not self.rows_allowed(op["sheet"]):
                raise EditRefused("Columns cannot be added to this sheet.")
            op["count"] = max(1, min(int(op.get("count") or 1), 50))
            if not 1 <= int(op["before"]) <= self.wb[op["sheet"]].max_column + 1:
                raise EditRefused("Choose a column inside the sheet.")
        elif op["type"] in ("insert_rows", "fsa_line", "delete_rows"):
            if not self.rows_allowed(op["sheet"]):
                raise EditRefused("Rows cannot be added to this sheet.")
            if op["type"] == "fsa_line":
                op["name"] = re.sub(r"\s+", " ", str(op.get("name") or "")).strip()
                if op["sheet"] not in FSA or not op["name"] or len(op["name"]) > 80:
                    raise EditRefused("Type a name for the new line.")
            else:
                op["count"] = max(1, min(int(op.get("count") or 1), 50))
            if not 2 <= int(op["before"]) <= self.wb[op["sheet"]].max_row + 1:
                raise EditRefused("Choose a row inside the sheet.")
        try:
            changed = self._apply(op)
        except rows.RowsInUse as exc:
            raise EditRefused(str(exc)) from exc
        self._record(op)
        if changed is None:
            self._recalculate_all()
            return None
        return self._recalculate_from(changed)

    def _check_formula(self, sheet: str, text: str) -> None:
        try:
            self._engine().formula(sheet, text)
        except calc.XlError:
            pass
        except Exception as exc:
            raise EditRefused("This formula could not be read.") from exc

    def take(self, writes, template) -> None:
        """Cells an agent has just filled, during the first run."""
        done = contributions.apply(self.wb, writes, template).written
        look.dress(self.wb)
        filled = {(r["sheet"], r["cell"]) for r in done}
        self.inputs["pending"] = [p for p in self.inputs.get("pending", []) if (p["sheet"], p["cell"]) not in filled]
        self.inputs.setdefault("sources", {}).update({f"{r['sheet']}!{r['cell']}": r["sources"] for r in done if r["sources"]})
        self._recalculate_from({(sheet, *coordinate_to_tuple(cell)) for sheet, cell in filled})
        self.taken += 1

    def _record(self, record: dict) -> None:
        store.append(self.deal_id, record)
        self.records.append(record)

    def undo(self, user: str) -> tuple[bool, set[tuple] | None]:
        done, _ = store.effective(self.records)
        if not done:
            return False, set()
        last = done[-1]
        self._record({"type": "undo", "id": uuid.uuid4().hex[:12], "user": user, "ts": store.now()})
        if last["type"] == "set" and last["id"] in self.before:
            cell, value, fmt = self.before.pop(last["id"])
            cell.value, cell.number_format = value, fmt
            earlier = [d for d in done[:-1] if d["id"] in self.before and self.before[d["id"]][0] is cell]
            if earlier:
                self.first[id(cell)][2] = earlier[-1]
            else:
                self.first.pop(id(cell), None)
            return True, self._recalculate_from({(cell.parent.title, cell.row, cell.column)})
        self.__init__(self.deal_id)
        return True, None

    def redo(self, user: str) -> tuple[bool, set[tuple] | None]:
        _, undone = store.effective(self.records)
        if not undone:
            return False, set()
        op = undone[-1]
        self._record({"type": "redo", "id": uuid.uuid4().hex[:12], "user": user, "ts": store.now()})
        changed = self._apply(op)
        if changed is None:
            self._recalculate_all()
            return True, None
        return True, self._recalculate_from(changed)


# ---------------------------------------------------------------------------------------------- open workbooks
_open: "OrderedDict[str, tuple[tuple, Case]]" = OrderedDict()
KEPT = 3


def _stamp(deal_id: str) -> tuple:
    base = store.folder(deal_id) / "base.xlsx"
    edits = store.folder(deal_id) / "edits.jsonl"
    return base.stat().st_mtime_ns, edits.stat().st_size if edits.exists() else 0


def get(deal_id: str) -> Case:
    """The case's workbook, from memory when the files have not changed. Call under store.lock(deal_id)."""
    stamp = _stamp(deal_id)
    held = _open.get(deal_id)
    if held is None or held[0] != stamp:
        held = (stamp, Case(deal_id))
        _open[deal_id] = held
    _open.move_to_end(deal_id)
    while len(_open) > KEPT:
        _open.popitem(last=False)
    return held[1]


def keep(deal_id: str) -> None:
    """After an edit: the copy in memory is the current one."""
    if deal_id in _open:
        _open[deal_id] = (_stamp(deal_id), _open[deal_id][1])


def forget(deal_id: str) -> None:
    _open.pop(deal_id, None)


def adopt(deal_id: str, case: Case) -> None:
    """A case just opened from the current files (to save a version, say) is the one to serve: opening the model
    again would repeat the reading, styling and recalculating, tens of seconds on a large case."""
    _open[deal_id] = (_stamp(deal_id), case)
    _open.move_to_end(deal_id)
    while len(_open) > KEPT:
        _open.popitem(last=False)


_warming: set[str] = set()


def warm(deal_id: str) -> None:
    """Open the case in the background, so the workbook is ready when someone looks at it."""
    import threading
    if deal_id in _warming or not store.exists(deal_id):
        return
    held = _open.get(deal_id)
    try:
        if held is not None and held[0] == _stamp(deal_id):
            return
    except OSError:
        return
    _warming.add(deal_id)

    def work():
        try:
            with store.lock(deal_id):
                get(deal_id)
        except Exception:                   # the grid opens it itself, and says what is wrong
            pass
        finally:
            _warming.discard(deal_id)
    threading.Thread(target=work, name=f"warm-{deal_id}", daemon=True).start()
