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
            title = "Src - " + re.sub(r"[\\/:*?\[\]]", "_", sheet)
            title = title[:26]
            index = 2
            name = title
            while name.casefold() in {t.casefold() for t in self.workbook.sheetnames}:
                name = f"{title} {index}"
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

    def formula(self, refs, total):
        terms = []
        fixed = []
        if not refs or not math.isclose(sum(r["value"] for r in refs), total, abs_tol=1e-6):
            return None
        for ref in refs:
            sheet = self._sheet(ref["file"], ref.get("sheet"))
            coordinate = ref.get("cell")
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
