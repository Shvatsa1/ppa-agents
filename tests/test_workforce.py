"""Workforce column matching. Later tests in this file cover pay, grades and the agent."""
from ppa.agents.contributory_assets.columns import (
    basis_from_header, header_is_usable, match_headers, redacted_columns, score_header,
)


def test_headers_match_synonyms_and_a_near_miss_at_90():
    headers = ["Emp. Code", "Designation", "Annual CTC", "Date of Joining", "Employee Name", "Status"]
    matched = match_headers(headers)
    assert matched["employee_id"] == 0
    assert matched["designation"] == 1
    assert matched["annual_pay"] == 2
    assert matched["joining_date"] == 3
    assert matched["status"] == 5
    name_hit = score_header("Employee Name")
    assert name_hit is None or name_hit[0] not in ("designation", "employee_id", "grade")
    assert header_is_usable(matched)
    assert redacted_columns(matched) == {0}


def test_monthly_ctc_is_monthly_not_annual():
    assert basis_from_header("Monthly CTC") == "monthly"
    assert basis_from_header("Cost to Company") == "annual"
    assert basis_from_header("Salary") is None


def test_a_name_column_does_not_count_as_a_usable_table():
    assert not header_is_usable(match_headers(["Employee Name", "Department"]))
