"""Synthetic, messy customer-wise revenue files for the Customer Attrition & CR agent tests.

Every name and number is invented. Files are generated into a folder at test time (never committed:
the data guard allows spreadsheets only under fixtures/synthetic/ and templates/).

    python tests/fixtures/customers/make_customer_files.py <out_dir>

Ground truth is declared here as data (PLANTED, TRAPS, PANEL), not computed by the code under test.
The answer key in tests/test_attrition_cr.py is worked out by hand from these definitions.

Fixture 1 (wide xlsx, ₹ lakh, FY2021-FY2024) holds:
  * 120 stable customers, 10 lakh every year (1,200 lakh a year)
  * 30 planted duplicate pairs; each pair merged is 20 lakh every year (600 lakh a year)
  * 3 trap pairs (6 customers) that must stay separate, 15 lakh every year each (90 lakh a year)
  * the panel: lost, returning, new and credit-note customers (values in PANEL)
  * a subtotal row, a grand total row, blank rows, a serial-number column, a heading row
"""
from __future__ import annotations

import csv
import random
import sys
from pathlib import Path

YEARS4 = [2021, 2022, 2023, 2024]

# (kind, canonical name, variant name, layout of values: "split" = both names 10 a year,
#  "handover" = canonical 20/20/0/0, variant 0/0/20/20)
PLANTED = [
    ("suffix", "Nimbus Tech Pvt Ltd", "Nimbus Tech Private Limited", "split"),
    ("suffix", "Quillon Agro Ltd", "Quillon Agro Limited", "split"),
    ("suffix", "Brightwater Dairy LLP", "Brightwater Dairy", "split"),
    ("suffix", "Corvane Motors Pvt. Ltd.", "Corvane Motors Pvt Ltd", "split"),
    ("suffix", "Halvorsen Retail Inc", "Halvorsen Retail Inc.", "split"),
    ("suffix", "Tamarind Pharma Co", "Tamarind Pharma Company", "split"),
    ("ampersand", "Rao & Sons Traders", "Rao and Sons Traders", "split"),
    ("ampersand", "Mehra & Patel Exports", "Mehra and Patel Exports", "split"),
    ("ampersand", "Lark & Finch Foods", "Lark and Finch Foods", "split"),
    ("ampersand", "Dune & Delta Shipping Pvt Ltd", "Dune and Delta Shipping Pvt Ltd", "split"),
    ("ms", "M/s Kaveri Foods", "Kaveri Foods Ltd", "split"),
    ("ms", "M/s. Saffron Weaves", "Saffron Weaves", "split"),
    ("ms", "M/S Ironleaf Castings", "Ironleaf Castings Pvt Ltd", "split"),
    ("ms", "Messrs Orchid Plastics", "Orchid Plastics", "split"),
    ("case", "ZORVEX LABS", "Zorvex Labs", "split"),
    ("case", "Pellucid-Optics Ltd", "Pellucid Optics Ltd", "split"),
    ("typo", "Lumen Electricals Pvt Ltd", "Lumen Electricls Pvt Ltd", "handover"),
    ("typo", "Copperline Cables Ltd", "Copperline Cabels Ltd", "handover"),
    ("typo", "Wexford Textiles", "Wexford Textlies", "handover"),
    ("typo", "Ashgrove Ceramics Pvt Ltd", "Ashgrove Ceramic Pvt Ltd", "handover"),
    ("typo", "Marlowe Instruments", "Marlowe Instrument", "handover"),
    ("typo_overlap", "Fenwick Hydraulics Ltd", "Fenwick Hydraulic Ltd", "split"),
    ("typo_overlap", "Ostrava Glassworks", "Ostrava Glasswork", "split"),
    ("typo_overlap", "Kilnworth Refractories", "Kilnworth Refractory", "split"),
    ("rename", "Vertex Engineering Works", "Vertex Engineering Works and Solutions", "handover"),
    ("rename", "Solace Healthcare Pvt Ltd", "Solace Healthcare Services Pvt Ltd", "handover"),
    ("rename", "Tidewell Logistics", "Tidewell Logistics Solutions", "handover"),
    ("branch", "Bluefin Couriers", "Bluefin Couriers - Pune", "split"),
    ("branch", "Harrowgate Mills Ltd", "Harrowgate Mills Ltd (Chennai)", "split"),
    ("branch", "Pinecrest Hotels", "Pinecrest Hotels Hyderabad", "split"),
]

TRAPS = [   # pairs that must never be merged or suggested
    ("parent_subsidiary", "Kestrel Industries Ltd", "Kestrel Industries Holdings Ltd"),
    ("geography", "Granite Software India Pvt Ltd", "Granite Software UK Ltd"),
    ("near_identical", "Sterling Paints Pvt Ltd", "Sterling Prints Pvt Ltd"),
]

# name -> values FY2021..FY2024 (lakh); None = cell left blank in the file
PANEL = {
    "Ardent Polymers Ltd": [100, 0, 0, 0],          # lost in FY2022
    "Bellweather Studios": [50, 0, 40, 45],          # lost in FY2022, returns in FY2023 (not new)
    "Cobalt Ridge Mining": [80, 70, 0, 0],           # lost in FY2023
    "Driftwood Interiors": [60, 60, 60, 0],          # lost in FY2024
    "Emberly Biotech": [None, 30, 30, 30],           # new in FY2022
    "Foxglove Analytics": [None, None, None, 25],    # new in FY2024
    "Credit Note - Ardent Polymers": [-5, -5, 0, 0],  # credit note line, kept as its own row
    "CN adjustment - misc": [0, -3, 0, 0],           # second credit note
}

_SYL = ["ka", "lo", "mi", "ven", "tor", "sa", "ri", "qua", "zel", "bra", "dun", "ex", "fa", "gor", "hal",
        "ish", "jan", "kor", "lum", "nev", "ost", "pra", "rul", "sev", "tam", "ul", "vor", "wex", "yan", "zon",
        "be", "co", "de", "ni", "pe", "ru", "ta", "vi", "yo", "zu", "ga", "hu", "je", "no", "po"]
_IND = ["Foods", "Metals", "Textiles", "Pharma", "Logistics", "Systems", "Chemicals", "Auto Parts", "Packaging",
        "Electronics", "Garments", "Builders", "Agencies", "Paper", "Rubber", "Glass", "Tools", "Seeds"]


def filler_names(n: int = 120, seed: int = 7, avoid: list[str] | None = None) -> list[str]:
    """Invented names whose first words differ and that are not near-duplicates of each other."""
    rng = random.Random(seed)
    pool = [a + b for a in _SYL for b in _SYL if a != b] + [a + b + c for a in _SYL[:10] for b in _SYL[10:20]
                                                            for c in _SYL[20:]]
    rng.shuffle(pool)
    out: list[str] = []
    # names are only ever compared within a block (same first word or same first three letters), so a
    # unique three-letter prefix per name keeps fillers out of every comparison
    prefixes = {a.lower().replace("m/s", "").replace("messrs", "").strip()[:3] for a in (avoid or [])}
    for w in pool:
        if len(out) == n:
            break
        if w[:3] in prefixes:
            continue
        prefixes.add(w[:3])
        out.append(f"{w.capitalize()} {rng.choice(_IND)}" + rng.choice(["", " Pvt Ltd", " Ltd", ""]))
    if len(out) < n:
        raise RuntimeError("not enough distinct invented names")
    return out


def customer_table(years: list[int] = YEARS4) -> list[tuple[str, list[float | None], str]]:
    """(name, values in lakh per year, group) in file order. Group: filler / planted / trap / panel."""
    rows: list[tuple[str, list, str]] = []
    reserved = [p[1] for p in PLANTED] + [p[2] for p in PLANTED] + [t[1] for t in TRAPS] + \
               [t[2] for t in TRAPS] + list(PANEL)
    fillers = filler_names(120, avoid=reserved)
    m = len(years)
    for i, name in enumerate(fillers):
        rows.append((name, [10.0] * m, "filler"))
        if i == 59:                                        # planted pairs in the middle of the list
            for kind, a, b, how in PLANTED:
                if how == "split":
                    rows.append((a, [10.0] * m, "planted"))
                else:
                    h = m // 2
                    rows.append((a, [20.0] * h + [0.0] * (m - h), "planted"))
            for kind, a, b in TRAPS:
                rows.append((a, [15.0] * m, "trap"))
    for kind, a, b, how in PLANTED:                        # variants towards the end, as in real files
        if how == "split":
            rows.append((b, [10.0] * m, "planted"))
        else:
            h = m // 2
            rows.append((b, [None] * h + [20.0] * (m - h), "planted"))
    for kind, a, b in TRAPS:
        rows.append((b, [15.0] * m, "trap"))
    if m == 4:
        for name, vals in PANEL.items():
            rows.append((name, list(vals), "panel"))
    return rows


def fy_label(y: int) -> str:
    return f"FY {y - 1}-{str(y)[2:]}"


# ----------------------------------------------------------------------------- writers
def write_wide(path: Path, years=YEARS4, scale: float = 1.0, caption: str = "(₹ in lakh)",
               year_scale: dict[int, float] | None = None) -> Path:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Customer revenue"
    ws["A1"] = "Customer-wise revenue (synthetic test data)"
    ws["A2"] = caption
    ws.append([])
    ws.append(["S.No", "Customer Name", "Region"] + [fy_label(y) for y in years] + ["Growth %"])
    rows = customer_table(years)
    sno = 0
    for i, (name, vals, grp) in enumerate(rows):
        sno += 1
        cells = []
        for y, v in zip(years, vals):
            f = (year_scale or {}).get(y, 1.0)
            cells.append(None if v is None else round(v * scale * f, 6))
        ws.append([sno, name, "Domestic" if i % 2 else "Export"] + cells + [None])
        if i == 40:
            ws.append([])                                  # blank rows
            ws.append([None, None, None])
        if i == 90:                                        # a subtotal of the 91 rows above
            sub = []
            for j, y in enumerate(years):
                f = (year_scale or {}).get(y, 1.0)
                sub.append(round(sum((r[1][j] or 0) for r in rows[:91]) * scale * f, 6))
            ws.append([None, "Sub-total (A)", None] + sub)
    grand = []
    for j, y in enumerate(years):
        f = (year_scale or {}).get(y, 1.0)
        grand.append(round(sum((r[1][j] or 0) for r in rows) * scale * f, 6))
    ws.append([])
    ws.append([None, "Grand Total", None] + grand)
    wb.save(path)
    return path


def write_long_monthly_csv(path: Path, years=YEARS4) -> Path:
    """Absolute rupees, one row per customer per month, no unit caption, a total row at the end."""
    rows = customer_table(years)
    months = ["Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec", "Jan", "Feb", "Mar"]
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Month", "Party Name", "Invoice Amount"])
        total = 0
        for name, vals, grp in rows:
            for y, v in zip(years, vals):
                if not v:
                    continue
                rupees = int(round(v * 100000))
                base, rem = divmod(rupees, 12)
                for k, mo in enumerate(months):
                    cal_year = y - 1 if k < 9 else y
                    amt = base + (rem if k == 11 else 0)
                    w.writerow([f"{mo}-{cal_year}", name, f"{amt:,}"])
                    total += amt
            w.writerow([])
        w.writerow(["", "Total", f"{total:,}"])
    return path


def write_per_sheet_year(path: Path, years=YEARS4) -> Path:
    """One sheet per fiscal year, ₹ crore; customers with no revenue that year are left out."""
    from openpyxl import Workbook
    wb = Workbook()
    wb.remove(wb.active)
    rows = customer_table(years)
    for j, y in enumerate(years):
        ws = wb.create_sheet(f"FY{y}")
        ws["A1"] = "Sales by customer (Rs. in Crore)"
        ws.append([])
        ws.append(["Customer", "Net Sales"])
        tot = 0.0
        for name, vals, grp in rows:
            v = vals[j]
            if v is None or v == 0:
                continue
            ws.append([name, round(v / 100, 8)])
            tot += v / 100
        ws.append(["Total", round(tot, 8)])
    wb.save(path)
    return path


def write_years_variant(path: Path, m: int) -> Path:
    """A small wide file with m years (FY2021 onwards): 10 stable customers and one lost in the last year."""
    from openpyxl import Workbook
    years = list(range(2021, 2021 + m))
    wb = Workbook()
    ws = wb.active
    ws.title = "Revenue"
    ws["A1"] = "Amounts in ₹ lakh"
    ws.append(["Client"] + [f"FY{str(y)[2:]}" for y in years])
    names = filler_names(11, seed=11)
    for n in names[:10]:
        ws.append([n] + [10.0] * m)
    ws.append([names[10]] + [10.0] * (m - 1) + [0.0])
    wb.save(path)
    return path


def make_all(out: Path) -> dict[str, Path]:
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "wide": write_wide(out / "customers_wide_lakh.xlsx"),
        "long": write_long_monthly_csv(out / "customers_long_monthly.csv"),
        "per_sheet": write_per_sheet_year(out / "customers_by_year_crore.xlsx"),
        "off12": write_wide(out / "customers_wide_off12.xlsx", year_scale={2023: 1.12}),
    }
    for m in (2, 4, 6):
        files[f"years{m}"] = write_years_variant(out / f"customers_{m}_years.xlsx", m)
    return files


if __name__ == "__main__":
    for k, p in make_all(Path(sys.argv[1] if len(sys.argv) > 1 else "customer_fixtures")).items():
        print(k, p)
