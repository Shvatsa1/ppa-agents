"""Reading customer revenue files in any layout (ppa.intake.customers)."""
from ppa.intake import units
from ppa.intake.customers import infer_unit, parse_number, read_customer_file

# hand totals of fixture 1 in ₹ lakh (see tests/test_customer_relationships_agent.py)
TOTAL = {2021: 2175.0, 2022: 2042.0, 2023: 2020.0, 2024: 1990.0}


def _totals(read, to="INR_lakh"):
    return {y: units.convert(sum(r.values.get(y, 0.0) for r in read.rows), read.unit or "INR", to)
            for y in read.years}


def test_wide_lakh(customer_files):
    r = read_customer_file(customer_files["wide"])
    assert r.layout == "wide" and r.unit == "INR_lakh" and r.years == [2021, 2022, 2023, 2024]
    assert all(abs(_totals(r)[y] - v) < 1e-6 for y, v in TOTAL.items())
    assert {d.label for d in r.dropped} == {"Sub-total (A)", "Grand Total"}
    assert r.blank_rows >= 2
    assert sorted(c.name for c in r.rows if c.flag == "credit_note") == ["CN adjustment - misc",
                                                                         "Credit Note - Ardent Polymers"]
    row = next(c for c in r.rows if c.name == "Ardent Polymers Ltd")
    assert row.sheet == "Customer revenue" and row.cells[2021].startswith("D")


def test_long_monthly_csv_absolute(customer_files):
    r = read_customer_file(customer_files["long"])
    assert r.layout == "long" and r.unit is None            # no caption: inferred against FSA revenue
    tot = {y: sum(c.values.get(y, 0.0) for c in r.rows) for y in r.years}
    assert all(abs(tot[y] - v * 1e5) < 1e-3 for y, v in TOTAL.items())
    unit, ratio = infer_unit(tot, {y: v / 10 for y, v in TOTAL.items()}, "INR_mn")
    assert unit == "INR" and abs(ratio - 1) < 1e-9
    assert [d.label for d in r.dropped] == ["Total"]


def test_one_sheet_per_year_crore(customer_files):
    r = read_customer_file(customer_files["per_sheet"])
    assert r.layout == "per_sheet" and r.unit == "INR_crore"
    assert all(abs(_totals(r)[y] - v) < 1e-6 for y, v in TOTAL.items())
    assert len(r.rows) == len(read_customer_file(customer_files["wide"]).rows)


def test_same_customers_in_every_layout(customer_files):
    names = {k: {c.name for c in read_customer_file(customer_files[k]).rows} for k in ("wide", "long", "per_sheet")}
    assert names["wide"] == names["long"] == names["per_sheet"]


def test_unit_not_guessed_when_nothing_fits():
    assert infer_unit({2021: 123.0}, {2021: 1000.0}, "INR_mn") == (None, None)


def _mixed_currency_file(tmp_path, rate=80):
    """One sheet per stage: a single year named only in its header, then two years side by side, each with a
    billed amount and an empty converted column, a currency per row, and the company's own revenue below."""
    from openpyxl import Workbook
    wb = Workbook()
    a = wb.active
    a.title = "Latest"
    b = wb.create_sheet("Middle")
    top = "INR per 1 USD" if rate else "Rates to follow"
    a.append(["Extract, INR million"])
    a.append([top, None, None, rate])
    a.append(["Account (as exported)", "Geo", "CCY", "Mar-26 amount (native ccy)", "INR mn @ sheet rate (FY26)"])
    for r in (["Alder Pvt Ltd", "A", "INR", 100], ["Birch Inc", "A", "USD", 2], ["Subtotal A", None, None, 102],
              ["Reported revenue from operations, INR million", None, None, None, 270]):
        a.append(r)
    b.append(["Extract"])
    b.append([top, None, None, rate, None, rate and rate + 5])
    b.append(["Account (as exported)", "Geo", "CCY", "FY24 amount", "INR mn @ sheet rate (FY24)", "CY2025 amount",
              "INR mn @ sheet rate (FY25)"])
    for r in (["Alder Ltd", "A", "INR", 90, None, 95], ["Birch (US)", "A", "USD", 1, None, 2],
              ["Reported revenue from operations, INR million", None, None, None, 180, None, 280]):
        b.append(r)
    wb.save(tmp_path / "mixed.xlsx")
    return tmp_path / "mixed.xlsx"


def test_currency_column_converted_columns_and_header_years(tmp_path):
    r = read_customer_file(_mixed_currency_file(tmp_path))
    tot = {y: sum(c.values.get(y, 0.0) for c in r.rows) for y in r.years}
    assert tot == {2024: 90 + 80, 2025: 95 + 2 * 85, 2026: 100 + 2 * 80} and not r.no_rate
    assert {c.name for c in r.rows} == {"Alder Pvt Ltd", "Birch Inc", "Alder Ltd", "Birch (US)"}


def test_a_currency_without_a_rate_is_never_added_as_rupees(tmp_path):
    p = _mixed_currency_file(tmp_path, rate=None)
    r = read_customer_file(p)
    assert r.no_rate == ["USD"] and sum(c.values.get(2026, 0.0) for c in r.rows) == 100
    r = read_customer_file(p, fx=80)                                   # the consultant's rate
    assert not r.no_rate and sum(c.values.get(2026, 0.0) for c in r.rows) == 260


def test_names_that_change_form_or_country_between_years():
    from ppa.intake.names import same_over_time
    one = same_over_time([("A.B.C. Ltd (Germany)", {2024: 5.0}), ("ABC GmbH", {2025: 6.0}), ("ABC Ltd", {2023: 4.0}),
                          ("Others", {2023: 1.0}), ("Sundry", {2024: 1.0}), ("(acquired - see ABC)", {2024: 2.0})])
    assert len({one[n].replace(" ", "") for n in ("A.B.C. Ltd (Germany)", "ABC GmbH", "ABC Ltd",
                                                  "(acquired - see ABC)")}) == 1
    assert one["Others"] == one["Sundry"] != one["ABC Ltd"]
    # billed in the same year: two companies of one group, kept apart
    assert not same_over_time([("Bolt Ltd", {2023: 1.0, 2024: 1.0}), ("Bolt GmbH", {2024: 2.0})])
    assert not same_over_time([("Bolt Tools", {2023: 1.0}), ("Bolt Pumps", {2024: 2.0})])


def test_parse_number():
    assert parse_number("1,23,456.5") == 123456.5
    assert parse_number("(1,200)") == -1200
    assert parse_number("₹ 50") == 50
    assert parse_number("-") is None and parse_number("n/a") is None


def test_review_findings_reader(tmp_path):
    import csv
    from openpyxl import Workbook
    from ppa.intake.customers import _is_credit, _is_total
    # a customer whose name starts with "Total" is a customer; credit-note words need a credit-note label
    assert not _is_total("Total Oil India Pvt Ltd") and not _is_total("Total Logistics")
    assert _is_total("Total (A)") and _is_total("Domestic total") and _is_total("Grand Total")
    assert not _is_credit("Discount Tire Co") and not _is_credit("CN Industries") and _is_credit("CN - Acme")
    # part-year and budget columns are not read as full years
    wb = Workbook()
    ws = wb.active
    ws.append(["Customer", "FY22", "FY23", "9M FY24", "FY25 Budget"])
    ws.append(["Alpha Traders", 100, 100, 70, 120])
    ws.append(["Total Oil India Pvt Ltd", 50, 50, 40, 60])
    wb.save(tmp_path / "part.xlsx")
    r = read_customer_file(tmp_path / "part.xlsx")
    assert r.years == [2022, 2023] and len(r.rows) == 2 and "9M FY24" in r.notes[0]
    # long layout: invoice number is not the amount; calendar month + year go to the March fiscal year
    with open(tmp_path / "ym.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["Customer", "Invoice No", "Year", "Month", "Amount"])
        for inv, y, m in ((9001, 2021, "Apr"), (9002, 2021, "Dec"), (9003, 2022, "Feb"), (9004, 2022, "May")):
            w.writerow(["Alpha Traders", inv, y, m, 100])
    r = read_customer_file(tmp_path / "ym.csv")
    assert r.rows[0].values == {2022: 300.0, 2023: 100.0}
