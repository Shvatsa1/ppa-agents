"""CIQ sheet. Row and column positions live in LAYOUT; GT's own sheet may move them."""
from __future__ import annotations

from datetime import datetime

from ppa.agents.comparables.compute import selection_formula
from openpyxl.utils import range_boundaries

from ppa.excel import cells
from ppa.excel.contributions import CellWrite, excel_serial

_PEERS = cells.cell("ciq.peers")                               # A3:M200: header row, then one peer a row
_FIRST_COL, _HEADER_ROW, _, _LAST_ROW = range_boundaries(_PEERS)

LAYOUT = {
    "sheet": cells.sheet("ciq.peers"),
    "anchor": cells.cell("ciq.anchor"),
    "header_row": _HEADER_ROW,
    "first_data_row": _HEADER_ROW + 1,
    "last_owned_row": _LAST_ROW,
    "unlevered_col": "K",
    "de_col": "I",
    "beta_cell": cells.cell("ciq.beta"),
    "de_cell": cells.cell("ciq.de"),
    "headers": [
        "Symbol", "Company", "Similarity (1-5)", "Levered beta", "Weeks", "R²",
        "Debt (INR crore)", "Market value of equity (INR crore)", "D/E", "Tax rate",
        "Unlevered beta", "Debt basis", "Balance sheet date",
    ],
    "settings_labels": [
        "As-of date", "Window", "Frequency", "Index", "Beta type", "Selection", "Sources",
    ],
    "excluded_headers": ["Symbol", "Company", "Reason"],
}


def model_writes(state) -> list:
    comp = getattr(state, "comparables", None) or {}
    if not comp:
        return []
    settings = comp.get("settings") or {}
    table_on = bool(settings.get("write_peer_table", True))
    included = [c for c in comp.get("candidates") or [] if c.get("status") == "included"]
    writes: list[CellWrite] = []
    first = last = 0
    if table_on and (included or comp.get("candidates")):
        writes.extend(_table(comp, included))
        first, last = _data_span(len(included))
    writes.extend(_selection(comp, first, last, table_on and last >= first))
    return writes


def _table(comp: dict, included: list[dict]) -> list[CellWrite]:
    sheet = LAYOUT["sheet"]
    header_row = LAYOUT["header_row"]
    rows = [_peer_row(c) for c in included]
    writes = [CellWrite(sheet, f"A{header_row}", rows=[LAYOUT["headers"]], agent="comparables",
                        state_path="comparables.candidates", status="filled")]
    if rows:
        writes.append(CellWrite(
            sheet, f"A{LAYOUT['first_data_row']}", rows=rows, agent="comparables",
            state_path="comparables.candidates", status="filled"))
        for offset, candidate in enumerate(included):
            serial = _serial((candidate.get("display") or {}).get("balance_sheet"))
            if serial is None:
                continue
            cell = f"M{LAYOUT['first_data_row'] + offset}"
            writes.append(CellWrite(
                sheet, cell, serial, number_format="dd-mmm-yyyy", agent="comparables",
                state_path="comparables.candidates", status="filled"))
    settings_at = (LAYOUT["first_data_row"] + len(included) - 1 if included else header_row) + 2
    labels = list(zip(LAYOUT["settings_labels"], _setting_values(comp)))
    label_rows = []
    as_of_cell = None
    for label, value in labels:
        if label == "As-of date" and isinstance(value, int):
            label_rows.append([label, None])
            as_of_cell = value
        else:
            label_rows.append([label, value])
    if settings_at + len(label_rows) > LAYOUT["last_owned_row"]:
        return writes
    writes.append(CellWrite(
        sheet, f"A{settings_at}", rows=label_rows, agent="comparables",
        state_path="comparables.settings", status="filled"))
    if as_of_cell is not None:
        writes.append(CellWrite(
            sheet, f"B{settings_at}", as_of_cell, number_format="dd-mmm-yyyy",
            agent="comparables", state_path="comparables.as_of", status="filled"))
    excluded_at = settings_at + len(label_rows) + 1
    excluded = [c for c in comp.get("candidates") or [] if c.get("status") == "excluded"]
    room = LAYOUT["last_owned_row"] - excluded_at
    if room < 1 or not excluded:
        return writes
    body = [LAYOUT["excluded_headers"]]
    for candidate in excluded[: room - 1]:
        body.append([
            candidate.get("symbol") or "",
            candidate.get("name") or "",
            candidate.get("exclusion_reason") or "",
        ])
    writes.append(CellWrite(
        sheet, f"A{excluded_at}", rows=body, agent="comparables",
        state_path="comparables.candidates", status="filled"))
    return writes


def _selection(comp: dict, first: int, last: int, table_on: bool) -> list[CellWrite]:
    settings = comp.get("settings") or {}
    stat = settings.get("selection_stat") or "median"
    pairs = (
        (LAYOUT["beta_cell"], LAYOUT["unlevered_col"], "unlevered_beta"),
        (LAYOUT["de_cell"], LAYOUT["de_col"], "de"),
    )
    out = []
    for cell, column, key in pairs:
        raw = (comp.get("selected") or {}).get(key) or {}
        if not isinstance(raw, dict) or raw.get("status") not in ("filled", "overridden"):
            continue
        path = f"comparables.selected.{key}"
        if raw.get("status") == "overridden" or not table_on:
            out.append(CellWrite(
                LAYOUT["sheet"], cell, raw.get("value"), agent="comparables",
                state_path=path, status=raw.get("status")))
        else:
            out.append(CellWrite(
                LAYOUT["sheet"], cell, formula=selection_formula(stat, column, first, last),
                agent="comparables", state_path=path, status="filled"))
    return out


def _peer_row(candidate: dict) -> list:
    display = candidate.get("display") or {}
    return [
        candidate.get("symbol") or "",
        candidate.get("name") or "",
        display.get("similarity"),
        display.get("levered"),
        display.get("weeks"),
        display.get("r2"),
        display.get("debt_cr"),
        display.get("equity_cr"),
        display.get("de"),
        display.get("tax"),
        display.get("unlevered"),
        display.get("debt_basis") or "",
        _serial(display.get("balance_sheet")),
    ]


def _setting_values(comp: dict) -> list:
    settings = comp.get("settings") or {}
    window = settings.get("default_window_years")
    sources = comp.get("sources") or []
    # what the reader can check: the prices used and the peers. Never a file path or a store of ours.
    syms = [str(s.get("quote")) for s in sources
            if isinstance(s, dict) and str(s.get("file") or "").startswith("screener/") and s.get("quote")]
    source_text = "Weekly closing prices" + (f": {', '.join(syms)}" if syms else "")
    return [
        _serial(comp.get("as_of")),
        f"{window} years" if window else "",
        settings.get("beta_frequency") or "",
        comp.get("index_used") or settings.get("default_index") or "",
        settings.get("beta_type") or "",
        settings.get("selection_stat") or "",
        source_text,
    ]


def _data_span(count: int) -> tuple[int, int]:
    if count <= 0:
        return 0, 0
    first = LAYOUT["first_data_row"]
    return first, first + count - 1


def _serial(value):
    if value is None or value == "":
        return None
    if isinstance(value, int):
        return value
    text = str(value)[:10]
    try:
        return excel_serial(datetime.strptime(text, "%Y-%m-%d").date())
    except ValueError:
        return None
