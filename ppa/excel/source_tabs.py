"""Embed editable spreadsheet snapshots and build links to the cells used by Data Entry."""
from collections import Counter
from copy import copy
import math
from pathlib import Path
import re

from openpyxl import load_workbook
from openpyxl.utils import quote_sheetname
from openpyxl.utils.cell import coordinate_from_string
from openpyxl.utils.exceptions import CellCoordinatesException


class SourceTabs:
    def __init__(self, workbook, state, upload_dir):
        self.workbook = workbook
        counts = Counter(f.original_name for f in state.files)
        self.paths = {
            f.original_name: upload_dir / f.name
            for f in state.files
            if counts[f.original_name] == 1 and Path(f.name).suffix.lower() in {".xlsx", ".xlsm"}
        }
        self.copies = {}
        self.statement_cells = {}
        self.records = getattr(state.financials, "statement_tables", []) or []

    def _is_statement(self, file, sheet):
        return any(r.get("file") == file and r.get("sheet") == sheet and
                   r.get("kind") in ("pnl", "bs", "notes") for r in self.records)

    def _version(self, file, sheet):
        return next((int(r.get("version") or 1) for r in self.records
                     if r.get("file") == file and r.get("sheet") == sheet), 1)

    def add_statement_tables(self):
        from openpyxl.styles import Font, PatternFill
        from openpyxl.utils import get_column_letter
        divider = self.workbook.create_sheet("Client data >>")
        divider["A1"] = "Client data >>"
        master = next((i for i, ws in enumerate(self.workbook.worksheets) if ws.title.startswith("Master Data")),
                      self.workbook.index(divider))
        index = master + 1
        for rec in self.records:
            if rec.get("sheet") and rec.get("file") in self.paths:
                continue
            kind = rec.get("kind") or "pnl"
            label = {"pnl": "P&L", "bs": "BS", "notes": "Notes"}.get(kind, "P&L")
            name = f"FS_v{int(rec.get('version') or 1)} {label}"
            ws = self.workbook[name] if name in self.workbook.sheetnames else self.workbook.create_sheet(name)
            start = ws.max_row + (1 if ws.max_row > 1 or ws["A1"].value else 0)
            ws.cell(start, 1, f"{rec.get('file') or 'Client statement'} · {rec.get('page') or rec.get('sheet') or ''}").font = Font(bold=True)
            title_row, unit_row, header = start + 1, start + 2, start + 3
            title = rec.get("title") or label
            if rec.get("note_number") or rec.get("note_title"):
                title = f"Note {rec.get('note_number') or ''} {rec.get('note_title') or title}".strip()
            ws.cell(title_row, 1, title)
            ws.cell(unit_row, 1, rec.get("unit_text") or rec.get("unit") or "Unit not stated")
            ws.cell(header, 1, "Client line")
            ws.cell(header, 2, "Note")
            periods = rec.get("periods", [])
            for j, period in enumerate(periods, 3): ws.cell(header, j, period)
            page_col = 3 + len(periods)
            ws.cell(header, page_col, "Page")
            r = header + 1
            last_heading = None
            for row in rec.get("rows", []):
                heading = row.get("heading") or ""
                if heading and heading != last_heading:
                    ws.cell(r, 1, heading).font = Font(bold=True)
                    r += 1
                    last_heading = heading
                ws.cell(r, 1, row.get("label") or row.get("heading") or "")
                ws.cell(r, 2, row.get("note"))
                for j, period in enumerate(periods, 3):
                    val = row.get("values", {}).get(period)
                    if val is not None:
                        c = ws.cell(r, j, val); c.number_format = "#,##0.00;(#,##0.00);-"
                    source_cell = row.get("cells", {}).get(period)
                    self.statement_cells[(rec.get("file"), rec.get("sheet"), rec.get("page"), source_cell,
                                          period)] = (ws, r, j)
                ws.cell(r, page_col, rec.get("page"))
                r += 1
            ws.column_dimensions["A"].width = 48; ws.column_dimensions["B"].width = 12
            for col in range(3, page_col + 1): ws.column_dimensions[get_column_letter(col)].width = 16
            for cell in ws[header]: cell.font = Font(bold=True, color="FFFFFF"); cell.fill = PatternFill("solid", fgColor="000000")
        self.workbook._sheets.remove(divider)
        self.workbook._sheets.insert(index, divider)

    def _sheet(self, file, sheet):
        key = file, sheet
        if key not in self.copies:
            self.copies[key] = self._copy(file, sheet)
        return self.copies[key]

    def _copy(self, file, sheet):
        path = self.paths.get(file)
        if path is None or not sheet or not path.is_file():
            return None
        values = load_workbook(path, data_only=True, keep_links=False)
        try:
            if sheet not in values:
                return None
            src = values[sheet]
            prefix = f"FS_v{self._version(file, sheet)} " if self._is_statement(file, sheet) else "Client "
            title = (prefix + re.sub(r"[\\/:*?\[\]]", "_", sheet))[:31]
            index = 2
            name = title
            while name.casefold() in {t.casefold() for t in self.workbook.sheetnames}:
                name = f"{title[:27]} {index}"
                index += 1
            dst = self.workbook.create_sheet(name)
            for row in src.iter_rows():
                for cell in row:
                    if cell.value is None and not cell.has_style:
                        continue
                    out = dst[cell.coordinate]
                    out.value = cell.value
                    out.data_type = cell.data_type
                    if cell.has_style:
                        out.font = copy(cell.font)
                        out.fill = copy(cell.fill)
                        out.border = copy(cell.border)
                        out.alignment = copy(cell.alignment)
                        out.number_format = cell.number_format
            for col, dim in src.column_dimensions.items():
                dst.column_dimensions[col].width = dim.width
                dst.column_dimensions[col].hidden = dim.hidden
            for row, dim in src.row_dimensions.items():
                dst.row_dimensions[row].height = dim.height
                dst.row_dimensions[row].hidden = dim.hidden
            for region in src.merged_cells.ranges:
                dst.merge_cells(str(region))
            dst.freeze_panes = src.freeze_panes
            return dst
        finally:
            values.close()

    def place(self, ref):
        """(sheet, row, column) of a client figure on its FS tab. A reference may carry its page only in its cell
        ("p55 line 27")."""
        page = ref.get("page")
        if page is None and (m := re.match(r"p(\d+)\b", str(ref.get("cell") or ""))):
            page = int(m.group(1))
        return self.statement_cells.get((ref.get("file"), ref.get("sheet"), page, ref.get("cell"), ref.get("period")))

    def formula(self, refs, total):
        terms = []
        fixed = []
        if not refs or not math.isclose(sum(r["value"] for r in refs), total, abs_tol=1e-6):
            return None
        for ref in refs:
            sheet = self._sheet(ref["file"], ref.get("sheet"))
            coordinate = ref.get("cell")
            loc = self.place(ref)
            if loc is None:
                loc = self.statement_cells.get((ref.get("file"), ref.get("sheet"), ref.get("page"), coordinate))
            if loc is not None:
                sheet, row, col = loc
                coordinate = sheet.cell(row, col).coordinate
            factor = ref.get("multiplier")
            if sheet is not None and coordinate and factor is not None:
                try:
                    col, row = coordinate_from_string(coordinate)
                except CellCoordinatesException:
                    fixed.append(ref["value"])
                    continue
                value = sheet[coordinate].value
                if (type(value) in (int, float)
                        and math.isclose(value * factor, ref["value"], abs_tol=1e-6)):
                    terms.append(f"({quote_sheetname(sheet.title)}!${col}${row}*{factor:.16g})")
                    continue
            fixed.append(ref["value"])
        if not terms:
            return None
        if fixed:
            terms.append(f"({sum(fixed):.16g})")
        return "=ROUND(" + "+".join(terms) + ",6)"
