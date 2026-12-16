"""Small screen view helpers; workbook values remain owned by the workbook service."""
from __future__ import annotations

import re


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


def in_points(text: str) -> dict:
    """A question that lists several differences, as its sentence, the list and what follows."""
    text = text.strip()
    m = re.match(r"^(?P<lead>[^;]*?)\s*\((?P<list>[^;]+;.*?)\)(?=[.,\s]|$)(?P<rest>.*)$", text, re.S)
    if m and len(items := _split(m["list"])) > 1:
        return {"text": m["lead"].rstrip(" .") + ".", "points": items, "note": m["rest"].strip(" .,") + "." if m["rest"].strip(" .,") else ""}
    m = re.match(r"^(?P<lead>.*?[.:?])\s+(?P<list>[^.?:;]*;.*)$", text, re.S)
    if m and len(items := _split(m["list"])) > 2:
        return {"text": m["lead"], "points": items, "note": ""}
    return {"text": text, "points": [], "note": ""}


def _split(text: str) -> list[str]:
    return [x.strip().rstrip(".") for x in re.split(r";\s+", text) if x.strip(" .")]


def figures(body: dict | None, agent: str) -> list[dict]:
    """Result tiles. A figure that is not a number or a word yet is not calculated."""
    out = []
    for f in (body or {}).get("figures") or []:
        text = str(f.get("text") or "")
        blank = not text or text.startswith(("{", "["))
        out.append({"label": f["label"], "text": "Not calculated" if blank else text, "unit": "" if blank else f.get("unit") or "",
                    "path": None if blank else f.get("path"), "blank": blank, "suggested": f.get("status") == "suggested"})
    return out


_NEEDS = {"contributory_assets": ("headcount", "employee details"), "customer_contracts": ("order_book", "an order book"),
          "spa_reader": ("spa", "the share purchase agreement"), "customer_relationships": ("customer_list", "customer revenue"),
          "data_entry": ("client_data", "financial statements")}


def missing_file(agent: str, state) -> str | None:
    role, label = _NEEDS.get(agent, (None, None))
    return f"Needs {label}" if role and not any(f.role == role or role in f.also for f in state.files) else None


_TALLIES = (("pat", "Profit after tax"), ("total_assets", "Total assets"), ("total_equity_liabilities", "Total equity and liabilities"))


def _checks(state) -> list[dict]:
    """Each check over the years it ran on."""
    rows = []
    for key, label in _TALLIES:
        ran = [t for t in state.financials.tallies or [] if t["check"] == key and t["status"] != "not_checked" and not str(t["period"]).startswith("I:")]
        rows.append(_row(label, {t["period"] for t in ran if t["status"] == "pass"}, {t["period"] for t in ran}))
    balance = [c for c in state.financials.checks if "balance" in f"{c.name} {c.id}".lower() and c.period and not c.period.startswith("I:")]
    bad = {c.period for c in balance if c.status == "fail"}
    years = {c.period for c in balance}
    rows.append(_row("Balance sheet balances", years - bad, years))
    total = len(state.mapping_log)
    used = sum(1 for m in state.mapping_log if m.fsa_id and m.fsa_id not in ("unmapped", "ignore"))
    rows.append({"label": "Lines mapped", "result": f"{used} of {total}" if total else "Not checked", "failed": False})
    return rows


def _row(label: str, good: set, ran: set) -> dict:
    return {"label": label, "result": f"{len(good)} of {len(ran)} years" if ran else "Not checked", "failed": bool(ran - good)}


def _money(x) -> str:
    return "" if x is None else f"({abs(x):,.2f})" if x < 0 else f"{x:,.2f}"


def _difference(check) -> str:
    """One failed check in one line."""
    if m := re.match(r"In (?P<where>.+?), '(?P<line>.+?)' for (?P<year>\S+) is", check.message or ""):
        return (f"{m['year']}: {m['line']} is {_money(check.actual)}, its lines add to {_money(check.expected)}", m["where"])
    if check.expected is not None and check.actual is not None and check.period:
        return (f"{check.period}: lines give {_money(check.actual)}, client shows {_money(check.expected)}", "")
    return (check.message or check.name, "")


# what a failed check says; its name alone reads as if it had passed
_FAILED = {"Client total adds up": "Client totals do not add up", "Balance sheet balances": "Balance sheet does not balance",
           "No gaps in actual years": "A year is missing in the actuals"}


def attention(state, decisions: dict | None = None) -> dict:
    """What needs a person: failed checks grouped by cause, and decisions already taken on them."""
    decisions = decisions or {}
    asked = {q.field_path.rsplit(".", 1)[-1] for q in state.questions if not q.answer and q.field_path.startswith("financials.checks.")}
    if "pbt" in asked:
        asked.add("pat")                              # the same gap carries down to profit after tax
    causes: dict[str, dict] = {}
    for c in state.financials.checks:
        if c.status != "fail" or (c.id.startswith("sub:") and c.id.split(":")[1] in asked):
            continue
        text, where = _difference(c)
        name = c.name or c.id
        item = causes.setdefault(name, {"key": name, "name": _FAILED.get(name) or name.replace(" matches client", " does not match client"), "points": [], "files": []})
        if text not in item["points"]:
            item["points"].append(text)
        if where and where not in item["files"]:
            item["files"].append(where)
        item["find"], item["sheet"] = _where(name)
    done = {"client": [], "keep": []}
    for key, value in decisions.items():
        if value.get("action") in done:
            done[value["action"]].append({"name": key, "reason": value.get("reason", "")})
    return {"fixes": [x for x in causes.values() if x["key"] not in decisions], "with_client": done["client"], "kept": done["keep"],
            "waiting": state.supporting.get("waiting_for_files", []), "checks": _checks(state)}
