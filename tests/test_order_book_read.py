"""Order-book sheets: headers, total rows, type filter, and a model's column letters."""
from datetime import date
from openpyxl import Workbook

from ppa.agents.customer_contracts.read_table import read_book, read_grid, read_with_layout, total_mismatches

FYE = "03-31"


def test_period_columns_total_row_and_unit(tmp_path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Signed book"
    ws.append(["Open orders (Rs. in lakhs)"])
    ws.append(["Customer", "SOW", "FY26", "FY27", "Total"])
    ws.append(["Acme Components", "SOW-1", 100, 50, 150])
    ws.append(["Northwind", "SOW-2", 40, 10, 50])
    ws.append(["Total Energies", "SOW-9", 20, 5, 25])
    ws.append(["Signed SoWs", None, 160, 65, 225])
    hidden = wb.create_sheet("Old book")
    hidden.sheet_state = "hidden"
    hidden.append(["Customer", "Unexecuted"])
    hidden.append(["Should not be read", 999])
    path = tmp_path / "book.xlsx"
    wb.save(path)

    tables = read_book(path, "book.xlsx", FYE)
    assert len(tables) == 1
    table = tables[0]
    assert table.found and table.layout == "rules"
    assert table.unit == "INR_lakh"
    assert table.header_row == 2
    assert [r.customer for r in table.rows] == ["Acme Components", "Northwind", "Total Energies"]
    assert table.rows[0].sow == "SOW-1"
    assert table.rows[0].amounts == {"FY26": 100, "FY27": 50}
    assert table.rows[0].cells["FY26"] == "C3"
    assert table.totals[0].label == "Signed SoWs"
    assert total_mismatches(table) == []
    fy26 = next(c for c in table.columns if c.header == "FY26")
    assert fy26.span.start == date(2025, 4, 1) and fy26.span.end == date(2026, 3, 31)


def test_total_row_that_does_not_add_up():
    grid = [
        ["Customer", "Unexecuted"],
        ["Acme Components", 100],
        ["Northwind", 40],
        ["Grand total", 200],
    ]
    table = read_grid(grid, "book.xlsx", "Book", FYE)
    assert table.found
    assert [c.role for c in table.value_columns()] == ["open"]
    misses = total_mismatches(table)
    assert len(misses) == 1
    assert misses[0]["sheet_total"] == 200 and misses[0]["row_sum"] == 140


def test_type_column_keeps_orderbook_rows_only():
    grid = [
        ["Customer", "Type", "FY26"],
        ["Acme Components", "Orderbook", 80],
        ["Northwind", "Pipeline", 70],
        ["Zenith", None, 10],
    ]
    table = read_grid(grid, "book.xlsx", "Book", FYE)
    assert [r.customer for r in table.rows] == ["Acme Components", "Zenith"]
    assert table.dropped_type == ["Northwind"]


def test_rules_miss_a_sheet_the_model_can_point_at():
    grid = [
        ["Counterparty", "Ref", "Window A", "Window B"],
        ["Acme Components", "SOW-1", 30, 12],
    ]
    missed = read_grid(grid, "book.xlsx", "Book", FYE)
    assert missed.found is False
    found = read_with_layout(
        grid, "book.xlsx", "Book", FYE, header_row=1, customer_column="A",
        amount_columns=[("C", "Window A"), ("D", "not the header")], sow_column="B")
    assert found.found and found.layout == "model"
    assert found.rows[0].customer == "Acme Components"
    assert found.rows[0].sow == "SOW-1"
    assert found.rows[0].amounts == {"Window A": 30, "Window B": 12}
    unverified = [c for c in found.columns if c.period_unverified]
    assert [c.header for c in unverified] == ["Window B"]


def test_row_dates_are_kept_when_the_amount_has_no_period():
    grid = [
        ["Customer", "Start", "End", "Unexecuted"],
        ["Acme Components", date(2025, 10, 1), date(2026, 3, 31), 40],
    ]
    table = read_grid(grid, "book.xlsx", "Book", FYE)
    row = table.rows[0]
    assert row.start == date(2025, 10, 1) and row.end == date(2026, 3, 31)
    assert row.amounts == {"Unexecuted": 40}
