"""Small screen view helpers; workbook values remain owned by the workbook service."""
from __future__ import annotations


AGENT_LABELS = {
    "data_entry": "Data Entry", "spa_reader": "SPA Reader", "identification": "Identification",
    "comparables": "Comparable companies", "wacc": "WACC", "dcf": "DCF",
    "customer_relationships": "Customer relationships", "customer_contracts": "Customer contracts",
    "contributory_assets": "Workforce", "consideration_fv": "Consideration", "assembly": "Assembly",
}


def agent_label(name: str) -> str:
    return AGENT_LABELS.get(name, name.replace("_", " ").title())


def status_label(status: str | None) -> str:
    return {"not_run": "Not run", "queued": "Waiting", "running": "Reading", "done": "Done",
            "blocked": "Waiting", "error": "Could not finish", "not_built": "Planned"}.get(status, "Done")


def match_label(method: str | None) -> str:
    return {"llm": "Read in context", "synonym": "Known name", "client_memory": "Saved for this client",
            "fuzzy": "Similar name", "none": "Rule", "user": "Set by analyst"}.get(method, "Rule")


# the line of GT's statement a check is about: (words in the check, words in the line, tab)
_LINES = (("pbt", "pbt|profit before tax", "FSA-PL"), ("pat", "pat|profit after tax", "FSA-PL"),
          ("ebitda", "ebitda", "FSA-PL"), ("revenue", "total revenue", "FSA-PL"),
          ("total assets", "total assets", "FSA -BS"), ("balance", "total assets", "FSA -BS"),
          ("liabilities", "total liabilities|total equity", "FSA -BS"))


def _where(name: str) -> tuple[str, str]:
    words = name.lower()
    return next(((line, tab) for key, line, tab in _LINES if key in words), ("", ""))


def attention_view(case_data, decisions: dict | None = None) -> dict:
    decisions = decisions or {}
    checks = case_data.financials.checks
    questions = [q for q in case_data.questions if not q.answer]
    names = {
        "profit after tax": "Profit after tax", "total assets": "Total assets",
        "total equity and liabilities": "Total equity and liabilities",
        "balance": "Balance sheet balances", "mapped": "Lines mapped",
    }
    groups = {key: [] for key in names}
    for check in checks:
        text = f"{check.name} {check.id}".lower()
        key = next((k for k in names if k in text), None)
        if key:
            groups[key].append(check)
    periods = case_data.financials.periods_actual
    rows = []
    for key, label in names.items():
        entries = groups[key]
        if key == "mapped":
            total = len(case_data.mapping_log)
            passed = sum(1 for m in case_data.mapping_log if m.fsa_id and m.fsa_id not in ("unmapped", "ignore"))
            rows.append({"label": label, "result": f"{passed} of {total}" if total else "Not checked", "failed": False})
            continue
        good_periods = {c.period for c in entries if c.status == "pass" and c.period}
        fail_periods = [c for c in entries if c.status == "fail"]
        total = len(periods) or len({c.period for c in entries if c.period})
        ran = {c.period for c in entries if c.period}
        result = f"{len(good_periods)} of {total} years" if total and ran else "Not checked"
        rows.append({"label": label, "result": result, "failed": bool(fail_periods), "checks": fail_periods})
    failures_by_cause = {}
    for check in checks:
        if check.status != "fail":
            continue
        cause = check.name or check.id
        item = failures_by_cause.setdefault(cause, {"name": cause, "message": check.message, "periods": []})
        if check.period:
            item["periods"].append(check.period)
    failures = list(failures_by_cause.values())
    for item in failures:
        item["key"] = item["name"]
        item["find"], item["sheet"] = _where(item["name"])
        item["decision"] = decisions.get(item["key"])
    all_checked = bool(checks) and all(r["result"] != "Not checked" for r in rows[:-1])
    all_pass = all_checked and not failures
    with_client = [{"name": key, "reason": value.get("reason", "")}
                   for key, value in decisions.items() if value.get("action") == "client"]
    kept = [{"name": key, "reason": value.get("reason", "")}
            for key, value in decisions.items() if value.get("action") == "keep"]
    waiting = case_data.supporting.get("waiting_for_files", [])
    return {"fixes": [item for item in failures if not item["decision"]], "questions": questions,
            "with_client": with_client, "kept": kept, "waiting": waiting,
            "checks": rows, "all_pass": all_pass,
            "nothing_to_fix": not [item for item in failures if not item["decision"]] and not questions}
