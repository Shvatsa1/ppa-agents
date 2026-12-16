"""GT's look for the model: black header rows with white text, bold lined totals, boxed tables, fitted columns.

The template carries the formulas of GT's master sheet with almost none of its formatting. This sets formatting only:
no value, formula, row or column is touched. Rows are those of the template as it is copied into a model, so it runs
before any row is added. Running it twice gives the same result.
"""
from __future__ import annotations

import re
from copy import copy

from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries
from openpyxl.worksheet.dimensions import ColumnDimension

AMOUNT = r'_(* #,##0.00_);_(* \(#,##0.00\);_(* "-"??_);_(@_)'
WHOLE, PERCENT, FACTOR, TIMES, NUMBER = "#,##0", "0.00%", "0.0000", "0.00x", "0.00"
DATE, YEAR = "dd-mmm-yyyy;;", r'"FY"\ 0;;'                 # a date not entered yet stays blank
TITLE = 'General;-General;;@'                            # and so does a title

BLACK, WHITE, BLUE = "FF000000", "FFFFFFFF", "FF0000FF"
BAND = PatternFill("solid", fgColor=BLACK)
SHADE, SUGGESTED = PatternFill("solid", fgColor="FFD9D9D9"), PatternFill("solid", fgColor="FFFFE699")
THIN = Side(style="thin", color=BLACK)
WIDEST, NARROW = 70, 3

# band: header rows and result rows, white on black · wrap: headers on more than one line · total: bold between lines
# bold / under: headings · shade: grey row · box: outlined · notes: first footnote row · formats: later ones win
LOOK: dict[str, dict] = {
    "Inputs": dict(
        box=["B10:C20", "B23:C39", "B42:C52", "B56:E65"], bold=["C23", "B56"], blue=["C10:C20", "B24:C39", "C42:C52"],
        yellow=["D57:D65"], formats={"C13:C14": DATE, "C15": WHOLE, "C16:C17": NUMBER, "C42:C52 C57:D65": PERCENT}),
    "Summary": dict(
        band=["B8:E9", "B37:E37"], total=["B24:E24", "B33:E33", "B35:E35"], bold=["B10:E10", "B14", "B27", "B39"],
        under=["B12"], box=["B8:E41"], notes=44, formats={"E10:E41": AMOUNT}),
    "Consideration": dict(
        band=["B8:H8"], head=["B9:H9", "B49:F49"], total=["B36:H36"], bold=["B10", "B23", "B30", "B48"],
        box=["B8:H36", "B48:F52"],
        formats={"C10:H36": AMOUNT, "D10:D35 C50:C52": DATE, "E10:E35": PERCENT, "G10:G35 F50:F52": FACTOR}),
    "CR": dict(
        band=["B7:Z8", "B41:D41", "B55:Z56"], shade=["B28:Z28"], under=["B52", "B81", "B90"], bold=["B19"],
        total=["B9:Z9", "B13:Z13", "B14:Z14", "B17:Z17", "B28:Z28", "B32:Z32", "B59:Z59", "B71:Z71", "B88:D88",
               "B98:D98"],
        box=["B7:Z32", "B39:D41", "B55:Z73", "B75:C78", "B82:Z88", "B91:D98"], notes=47,
        formats={"C9:Z98": AMOUNT, "D7:Z7 D55:Z55": YEAR, "C16 D11:Z13 D16:Z16 C31 C58 D60:Z64 C64 C87:Z87 D93:D98": PERCENT,
                 "D30:Z30 D85:Z85 C77:C78": NUMBER, "D31:Z31 D86:Z86": FACTOR, "C75:C76": DATE}),
    "CC": dict(
        band=["B7:D8", "B37:D37"], shade=["B23:D23"], under=["B53"], bold=["B19"],
        total=["B9:D9", "B13:D13", "B14:D14", "B17:D17", "B23:D23", "B28:D28", "B60:D60"],
        box=["B7:D28", "B35:D37", "B54:N60", "I3:J6"], notes=44,
        formats={"D9:N60": AMOUNT, "D7": YEAR, "D11:D13 D16 C27 C55 D59:N59": PERCENT, "D26 D57:N57 J5:J6": NUMBER,
                 "D27 D58:N58": FACTOR, "J3:J4": DATE}),
    "Brand": dict(
        band=["B7:I8", "B35:D35"], shade=["B20:I20"], under=["B49"],
        total=["B10:I10", "B16:I16", "B20:I20", "B24:I24", "B56:D56"], box=["B7:I24", "B33:D35", "B50:N56", "B58:C61"],
        formats={"D10:N56": AMOUNT, "D7:I7": YEAR, "D11:I11 C13 C18 D19:I19 C23 D28:I28 C51 D55:N55": PERCENT,
                 "D22:I22 D53:N53 C60:C61": NUMBER, "D23:I23 D54:N54": FACTOR, "C58:C59": DATE}),
    "Workforce": dict(
        band=["B9:J9"], wrap=["B9:J9"], total=["B14:J14"], bold=["H17:J18"], over=["H17", "H18"], box=["B9:J14", "H17:J18"],
        formats={"D10:J20": AMOUNT, "C10:C14": WHOLE, "G10:H13": NUMBER, "B10:B13": TITLE, "M18:M20": AMOUNT}),
    "Contributory Assets": dict(
        band=["B7:I7"], total=["B9:I9"], bold=["B11:I11", "B17:I17", "B24:I24", "B39", "C15:D15", "D21"],
        box=["B7:I41", "D15", "D21"],
        formats={"D9:I24": AMOUNT, "D7:I7": YEAR, "C12:I15 C18:I21 C26:I27 D40:D41": PERCENT}),
    "WACC_US": dict(
        band=["B6:C6", "B13:C13", "B29:C29"], total=["B17:C17", "B22:C22", "B27:C27", "J37:P37"],
        bold=["J17", "J21", "J23:M23", "J33:M33", "L16", "G7"],
        box=["B6:C29", "J17:M20", "J23:M28", "J33:P37"],
        formats={"C8:C29 K17:M20 M16 K24:M28 N34:P36": PERCENT, "C8 C14": NUMBER, "K21 K34:M37": AMOUNT}),
    "WARA": dict(
        band=["B8:G8"], wrap=["B8:G8"], total=["B20:G20"], bold=["F22:H23", "H20"], box=["B8:G20"],
        formats={"C9:C20 L20:M27": AMOUNT, "D9:F23 H20:H23": PERCENT}),
    "DCF": dict(
        band=["B7:J8", "B63:C63", "B70:C70", "B74:C74"], shade=["B49:J49"], under=["B88"],
        total=["B9:J9", "B12:J12", "B37:J37", "B42:J42", "B49:J49", "B53:J53", "B58:J58", "B95:J95", "B97:J97"],
        box=["B7:J58", "B61:C70", "B73:C74", "L51:N54", "B89:J97"],
        formats={"C9:J97 L73": AMOUNT, "D7:J7": YEAR, "N51:N52": DATE, "M57:N57": TIMES, "D56:J56": FACTOR,
                 "C10:J10 C13:J13 C17:J17 C38:J38 C41:J41 C51 C56 C74 C97 L61:L62": PERCENT,
                 "D55:J55 N53:N54": NUMBER}),
    "Earnout": dict(
        band=["B7:F7"], bold=["B26:B27", "B31"], total=["B32:F32", "B33:F33", "B34:F34", "B35:F35", "B36:F36"],
        box=["B7:F36"], formats={"D8:F36": AMOUNT, "D10:F11": DATE, "D12:F18": PERCENT, "D19:F19": NUMBER}),
    "Revenue Disc Rate": dict(
        band=["B6:I6", "N6:U6", "B19:I19", "N19:U19", "B24:I24", "N25:U25"],
        total=["B17:I17", "B22:I22", "B33:I33", "N11:U11", "N32:U32"],
        box=["B6:I17", "N6:U11", "B19:I22", "N19:U20", "B24:I33", "N25:U32"],
        formats={"G7:I33 S7:U32": PERCENT, "G10:I10 S11:U11 S20:U20 S26:U28": NUMBER}),
    "EBITDA Dis Rate": dict(
        under=["C6"], head=["C8:F8"], total=["C15:F15", "C17:F17", "C19:F19", "C22:F22"], box=["C8:F22"],
        formats={"D10:F22": PERCENT}),
    "Operational Leverage": dict(
        band=["B8:H9", "Q8:U8"], total=["B10:H10", "B16:H16", "B18:H18", "B28:H28", "B29:H29", "B31:H31"],
        box=["B8:H31", "Q8:U11"],
        formats={"F10:H29 R8:U9": AMOUNT, "F12:H12 R10:U11": PERCENT, "F20:H20 H31 Q23:U23": NUMBER,
                 "F21:H22": FACTOR, "Q19 Q21:U21 Q25:U25": DATE}),
    "Attrition": dict(
        band=["A9:Y10"], under=["B7"], total=["A112:Y112", "B121:H121"], bold=["B116:H116", "B123:H123", "B128:H128"],
        box=["A9:Y112", "B113:H130"], left=["B10:D10"],
        formats={"B11:D110": TITLE, "E11:Y128": AMOUNT, "E10:Y10": YEAR, "D118:H121 D124:H126 D129:H130": PERCENT}),
}
BY_UNIT = [("inr", AMOUNT), ("%", PERCENT), ("premium over", PERCENT), ("debt weight", PERCENT), ("date", DATE),
           ("fiscal year", "0"), ("factor", NUMBER), ("months", NUMBER), ("years", NUMBER)]


def _cells(ws, area: str):
    for part in area.split():
        c1, r1, c2, r2 = range_boundaries(part)
        for r in range(r1, r2 + 1):
            for c in range(c1, c2 + 1):
                yield ws.cell(r, c)


def _font(cell, **changes) -> None:
    """Arial 10 with the cell's bold, italic, underline and colour, plus `changes`. Cells that start with the same
    font end with the same font, so the result is worked out once per font and handed to the rest by its index:
    building a Font per cell made opening a large case take a quarter of a minute."""
    if not getattr(cell, "_style", None):            # a cell written in memory has no style record until styled
        f = cell.font
        cell.font = Font(**{**dict(name="Arial", sz=10, b=f.b, i=f.i, u=f.u, color=f.color), **changes})
        return
    wb = cell.parent.parent
    cache = wb.__dict__.setdefault("_ppa_fonts", {})
    key = (cell._style.fontId, tuple(sorted((k, repr(v)) for k, v in changes.items())))
    done = cache.get(key)
    if done is not None:
        cell._style.fontId = done
        return
    f = cell.font
    now = dict(name="Arial", sz=10, b=f.b, i=f.i, u=f.u, color=f.color)
    cell.font = Font(**{**now, **changes})
    cache[key] = cell._style.fontId


def _edge(cell, **sides) -> None:
    b = cell.border
    cell.border = Border(**{**dict(left=b.left, right=b.right, top=b.top, bottom=b.bottom), **sides})


def _box(ws, area: str) -> None:
    c1, r1, c2, r2 = range_boundaries(area)
    for r in range(r1, r2 + 1):
        _edge(ws.cell(r, c1), left=THIN)
        _edge(ws.cell(r, c2), right=THIN)
    for c in range(c1, c2 + 1):
        _edge(ws.cell(r1, c), top=THIN)
        _edge(ws.cell(r2, c), bottom=THIN)


def _is_formula(value) -> bool:
    return isinstance(value, str) and value.startswith("=")


def _band(ws, area: str, wrap: bool = False) -> None:
    first = range_boundaries(area)[0]
    for cell in _cells(ws, area):
        cell.fill = copy(BAND)
        _font(cell, b=True, color=WHITE)
        if cell.column > first:
            cell.alignment = Alignment(horizontal="center" if wrap else "right", vertical="center", wrap_text=wrap)
        elif wrap:
            cell.alignment = Alignment(vertical="center", wrap_text=True)


def _inputs_v2(ws) -> None:
    """Our inputs tab: each block is a heading, a Label/Value header row and its lines."""
    for r in range(1, ws.max_row + 1):
        label, unit = ws.cell(r, 2).value, str(ws.cell(r, 7).value or "").casefold()
        if label in ("Label", "Headline"):
            _band(ws, f"B{r}:I{r}")
            for c in range(3, 10):
                ws.cell(r, c).alignment = Alignment(horizontal="right" if c < 5 else "left")
        elif isinstance(label, str) and (r == 1 or ws.cell(r + 1, 2).value == "Label" or label.startswith("Discount Rates")):
            _font(ws.cell(r, 2), b=True, u="single")
        fmt = next((f for key, f in BY_UNIT if key in unit), None)
        if fmt:
            for c in (3, 4):
                ws.cell(r, c).number_format = fmt
    _font(ws["C33"], b=True)
    for area, fmt in {"C4:C10 C16:C17": AMOUNT, "C11:C15 C52:C62": PERCENT, "C25": WHOLE, "C26:C27": NUMBER}.items():
        for cell in _cells(ws, area):
            cell.number_format = fmt


def look_of(ws) -> dict:
    """The sheet's entry in LOOK. Attrition's is moved to where its rows and years are: the template has 100
    customers and four years, a case as many as its file."""
    look = LOOK.get(ws.title, {})
    if ws.title != "Attrition":
        return look
    from ppa.excel.attrition_cr import detect_layout
    try:
        n, m = detect_layout(ws)
    except ValueError:
        return look
    columns = {"H": get_column_letter(4 + m), "Y": get_column_letter(5 * m + 5)}

    def move(area: str) -> str:
        return re.sub(r"([A-Z]+)(\d+)", lambda at: columns.get(at[1], at[1])
                      + str(int(at[2]) + (n - 100 if int(at[2]) >= 110 else 0)), area)
    moved = {key: {move(a): f for a, f in value.items()} if isinstance(value, dict) else [move(a) for a in value]
             for key, value in look.items()}
    from ppa.excel.attrition_cr import top_n_row
    if top_n_row(ws):                                   # the gt_top_n rows below the summary (template rows 132-136)
        extra = {"box": ["B132:H136"], "bold": ["B136:H136"],
                 "formats": {"D132": WHOLE, "D133 E135": AMOUNT, "E134:H134 D136": PERCENT}}
        for key, value in extra.items():
            if isinstance(value, dict):
                moved.setdefault(key, {}).update({move(a): f for a, f in value.items()})
            else:
                moved[key] = list(moved.get(key, [])) + [move(a) for a in value]
    return moved


def dress(wb) -> None:
    from ppa.excel.ownership import OWNERSHIP
    for name in (*LOOK, "Inputs_v2"):
        if name not in wb.sheetnames:
            continue
        ws, look = wb[name], look_of(wb[name])
        ws.sheet_view.showGridLines = False
        for cell in list(ws._cells.values()):
            typed = isinstance(cell.value, (int, float)) and not isinstance(cell.value, bool)
            if cell.value == "Na":
                cell.alignment = Alignment(horizontal="right")
            _font(cell, **({"color": BLUE} if name != "Attrition" and (typed or (name, cell.coordinate) in OWNERSHIP) else {}))
        if name == "Inputs_v2":
            _inputs_v2(ws)
            continue
        if name != "Attrition":
            ws.sheet_properties.tabColor = BLACK
        for areas, fmt in look.get("formats", {}).items():
            for cell in _cells(ws, areas):
                cell.number_format = fmt
        for area in look.get("blue", ()):
            for cell in _cells(ws, area):
                _font(cell, color=BLUE)
        for area in look.get("yellow", ()):
            for cell in _cells(ws, area):
                cell.fill = copy(SUGGESTED)
                _edge(cell, left=THIN, right=THIN, top=THIN, bottom=THIN)
        for area in look.get("shade", ()):
            for cell in _cells(ws, area):
                cell.fill = copy(SHADE)
        for area in (*look.get("bold", ()), *look.get("total", ()), *look.get("head", ())):
            for cell in _cells(ws, area):
                _font(cell, b=True)
        for area in look.get("total", ()):
            for cell in _cells(ws, area):
                _edge(cell, top=THIN, bottom=THIN)
        for area in look.get("head", ()):
            first = range_boundaries(area)[0]
            for cell in _cells(ws, area):
                _edge(cell, bottom=THIN)
                if cell.column > first:
                    cell.alignment = Alignment(horizontal="right")
        for area in look.get("under", ()):
            for cell in _cells(ws, area):
                _font(cell, b=True, u="single")
        for area in look.get("band", ()):
            _band(ws, area, wrap=area in look.get("wrap", ()))
        for area in look.get("left", ()):
            for cell in _cells(ws, area):
                cell.alignment = Alignment(horizontal="left")
        for area in look.get("box", ()):
            _box(ws, area)
        if notes := look.get("notes"):
            for cell in [c for (r, _), c in ws._cells.items() if r >= notes and r < notes + 9]:
                if cell.value is not None:
                    heading = cell.value == "Footnotes:"
                    _font(cell, **({"b": True, "u": "single"} if heading else {"i": True, "sz": 9}))
        _title(ws)
        if name == "Attrition":
            ws.freeze_panes = "E11"
    if "Master Data" in wb.sheetnames:                  # files built before the header rows turned black
        for row in wb["Master Data"].iter_rows(min_row=1, max_row=8):
            for cell in row:
                if cell.fill.fill_type == "solid" and str(cell.fill.fgColor.rgb)[-6:] == "4F2D7F":
                    cell.fill = copy(BAND)


def _title(ws) -> None:
    """The five lines at the top left, the first one bold over a line, with the exhibit number at the right."""
    if not _is_formula(ws["A1"].value):
        return
    last = max(c for (_, c), x in ws._cells.items() if x.value is not None)
    for r in range(1, 7):
        ws.cell(r, 1).number_format = TITLE
    for c in range(1, last + 1):
        cell = ws.cell(1, c)
        _font(cell, b=True)
        _edge(cell, bottom=THIN)
        if c > 1 and cell.value is not None:
            cell.alignment = Alignment(horizontal="right")


# ------------------------------------------------------------------------------------------------ column widths
def _width(text: str, cell) -> float:
    """Characters a cell needs. Capitals and bold are wider than figures."""
    size = (cell.font.sz or 11) / 11
    wide = sum(1.25 if ch.isupper() or ch in "MW%@&" else 1 for ch in text)
    return wide * size * (1.1 if cell.font.b else 1.02) + 2


def widths(ws, text, last_row: int = 10 ** 6) -> dict[int, float]:
    """The width each column needs to show every cell in full. `text(cell)` is what a cell shows.

    Titles and notes run over the empty cells beside them, as in Excel, so they do not stretch their column.
    """
    look = LOOK.get(ws.title)
    need: dict[int, float] = {}
    for (r, c), cell in ws._cells.items():
        if cell.value is None or r > last_row or cell.coordinate in ws.merged_cells:
            continue
        shown = text(cell)
        if not shown:
            continue
        lines = shown.split("\n")
        if cell.alignment.wrap_text:
            if look is None:
                continue                                # a wrapped cell is as wide as its own file made it
            size = max(max(_width(w, cell) for w in shown.split()), _width(shown, cell) / 3 + 2)
        else:
            size = max(_width(line, cell) for line in lines)
            if isinstance(cell.value, str) and _runs_over(ws, look, r, c, size):
                continue
        need[c] = max(need.get(c, 0), min(size, WIDEST))
    if look is not None:
        top = max((c for (_, c), x in ws._cells.items() if x.value is not None), default=1)
        need = {c: need.get(c, NARROW) if need.get(c, 0) > NARROW else NARROW for c in range(1, top + 1)}
        return {c: max(w, 12) if w > NARROW else w for c, w in need.items()}
    return {c: max(w, _now(ws, c)) for c, w in need.items() if w > _now(ws, c)}


def _runs_over(ws, look, r: int, c: int, size: float) -> bool:
    beside = ws._cells.get((r, c + 1))
    if beside is not None and beside.value is not None:
        return False
    if look is None:
        return size > 40
    if f"{get_column_letter(c)}{r}" in look.get("over", ()):
        return True
    return (c == 1 and r <= 6) or r >= look.get("notes", 10 ** 6) and r < look.get("notes", 0) + 9 or size > WIDEST


def _now(ws, c: int) -> float:
    for dim in ws.column_dimensions.values():
        if (dim.min or 0) <= c <= (dim.max or 0):
            return dim.width or 8.43
    return ws.sheet_format.defaultColWidth or 8.43


def fit(ws, text) -> None:
    """Set the widths in the file. A group of columns kept as one entry is split, so one column can change."""
    need = widths(ws, text)
    if not need:
        return
    for key, dim in list(ws.column_dimensions.items()):
        low, high = dim.min or 0, dim.max or 0
        inside = [c for c in need if low <= c <= high]
        if high > low and inside:
            del ws.column_dimensions[key]
            top = max(inside)
            for c in range(low, top + 1):
                _dimension(ws, c, c, dim)
            if top < high:
                _dimension(ws, top + 1, high, dim)
    for c, width in need.items():
        ws.column_dimensions[get_column_letter(c)].width = round(width, 1)


def _dimension(ws, low: int, high: int, like) -> None:
    letter = get_column_letter(low)
    new = ColumnDimension(ws, index=letter, width=like.width, hidden=like.hidden, min=low, max=high,
                          outlineLevel=like.outlineLevel, collapsed=like.collapsed)
    new._style = copy(like._style)
    ws.column_dimensions[letter] = new


def heights(ws, text, width_of) -> dict[int, int]:
    """Points for rows whose headers take more than one line."""
    out: dict[int, int] = {}
    for area in LOOK.get(ws.title, {}).get("wrap", ()):
        for cell in _cells(ws, area):
            lines, room = 1, max(width_of(cell.column), 5)
            used = 0.0
            for word in text(cell).split():
                w = _width(word, cell) - 1
                if used and used + w > room:
                    lines, used = lines + 1, 0.0
                used += w
            out[cell.row] = max(out.get(cell.row, 0), 14 * lines + 4)
    return out
