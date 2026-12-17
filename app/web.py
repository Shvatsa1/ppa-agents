"""Shared web helpers: templates and view-model builders used by several routes."""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from app.icons import icon

from ppa import config
from ppa.intake import fsa, units
from ppa.agents.registry import active_agents
from ppa.orchestrator import runner
from ppa.orchestrator.graph import build_graph, stages, topo_order
from ppa.state import edits, issues, lines
from ppa.state.models import DealState

APP_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(APP_DIR / "templates"))

STATUS_LABEL = {
    "not_run": "Not run", "queued": "Queued", "running": "Running", "done": "Done",
    "blocked": "Needs answers", "error": "Failed", "not_built": "Planned",
}
STATUS_TONE = {"running": "brand", "done": "emerald", "blocked": "amber", "error": "rose"}
CONF_TONE = {"high": "emerald", "medium": "neutral", "low": "amber"}
CLASS_LABEL = {
    "pnl": "P&L", "bs": "Balance sheet", "cashflow": "Cash flow", "projections": "Projections",
    "customer_list": "Customer list", "order_book": "Order book", "headcount": "Headcount",
    "fixed_asset_register": "Fixed asset register",
    "notes": "Notes", "other": "Other",
}
METHOD_LABEL = {"synonym": "GT synonym list", "client_memory": "Saved for this client", "fuzzy": "Close match",
                "llm": "Model (reasoned)", "user": "Set by analyst", "none": "Rule"}
templates.env.globals.update(STATUS_LABEL=STATUS_LABEL, STATUS_TONE=STATUS_TONE, CONF_TONE=CONF_TONE, CLASS_LABEL=CLASS_LABEL,
                             METHOD_LABEL=METHOD_LABEL)


def asset(name: str) -> str:
    """/static URL with the file's modification time, so browsers never keep a stale copy."""
    f = Path(__file__).parent / "static" / name
    v = int(f.stat().st_mtime) if f.exists() else 0
    return f"/static/{name}?v={v}"


templates.env.globals["asset"] = asset

# The firm's logo is kept out of the repo (public). Put it at local/brand/logo.svg on each machine;
# without it the header shows a plain text wordmark.
BRAND_LOGO = config.ROOT / "local" / "brand" / "logo.svg"


def brand_logo() -> str | None:
    if not BRAND_LOGO.is_file():
        return None
    return f"/brand/logo.svg?v={int(BRAND_LOGO.stat().st_mtime)}"


templates.env.globals["brand_logo"] = brand_logo
templates.env.filters["q"] = lambda s: quote(str(s), safe="")


def _num(v, dp: int = 1) -> str:
    if v is None or v == "":
        return ""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return str(v)
    if abs(x) < 0.5 * 10 ** -dp:
        return "–"
    return f"({abs(x):,.{dp}f})" if x < 0 else f"{x:,.{dp}f}"


templates.env.filters["num"] = _num
templates.env.globals["icon"] = icon


def _inline(text: str) -> str:
    """**bold** and `code` inside already-escaped text."""
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", text)


def markdown(text: str | None) -> Markup:
    """A small, safe Markdown subset for agent questions: paragraphs, **bold**, `code`, "- " lists and
    pipe tables (a "--:" separator cell right-aligns that column). Everything is HTML-escaped first."""
    if not text:
        return Markup("")
    out: list[str] = []
    blocks = re.split(r"\n\s*\n", str(escape(text)).strip())
    for block in blocks:
        lines = [ln.rstrip() for ln in block.split("\n") if ln.strip()]
        if lines and all(ln.lstrip().startswith("|") for ln in lines):
            rows = [[c.strip() for c in ln.strip().strip("|").split("|")] for ln in lines]
            sep = next((i for i, r in enumerate(rows) if all(re.fullmatch(r":?-{2,}:?", c) for c in r)), None)
            right = [c.endswith(":") for c in rows[sep]] if sep is not None else []
            head = rows[:sep] if sep is not None else []
            body = rows[sep + 1:] if sep is not None else rows
            cls = lambda i: ' class="r"' if i < len(right) and right[i] else ""
            html = "<table>"
            if head:
                html += "<thead>" + "".join("<tr>" + "".join(f"<th{cls(i)}>{_inline(c)}</th>" for i, c in enumerate(r))
                                            + "</tr>" for r in head) + "</thead>"
            html += "<tbody>" + "".join("<tr>" + "".join(f"<td{cls(i)}>{_inline(c)}</td>" for i, c in enumerate(r))
                                        + "</tr>" for r in body) + "</tbody></table>"
            out.append(html)
        elif lines and all(ln.lstrip().startswith("- ") for ln in lines):
            out.append("<ul>" + "".join(f"<li>{_inline(ln.lstrip()[2:])}</li>" for ln in lines) + "</ul>")
        else:
            out.append("<p>" + _inline("<br>".join(lines)) + "</p>")
    return Markup("".join(out))


templates.env.filters["md"] = markdown
# Answer options carry a machine id in brackets ("Other expenses [other_expenses]"): show the words only.
templates.env.filters["opt_label"] = lambda o: re.sub(r"\s*\[[A-Za-z0-9_]+\]\s*$", "", str(o))


def _filesize(n: int | None) -> str:
    n = n or 0
    return f"{n / 1024 / 1024:.1f} MB" if n >= 1024 * 1024 else f"{max(1, round(n / 1024))} KB"


templates.env.filters["filesize"] = _filesize


def _fsa_words(text: str | None) -> str:
    """The model sometimes writes FSA line codes in its reasons ("selling_marketing"): show the line's name."""
    ids = fsa.by_id()
    return re.sub(r"\b[a-z]+(?:_[a-z0-9]+)+\b", lambda m: ids[m.group(0)].label if m.group(0) in ids else m.group(0), text or "")


templates.env.filters["fsa_words"] = _fsa_words


def _src_chips(text: str | None) -> list[dict]:
    """Master Data's source text ("file › sheet; file p.2") as chips that point at the source cards."""
    out = []
    for part in [x.strip() for x in (text or "").split(";") if x.strip()]:
        m = re.match(r"(.+?) p\.(\d+)$", part)
        if m:
            file, where, key = m.group(1), f"p.{m.group(2)}", f"p{m.group(2)}"
        elif " › " in part:
            file, where = part.split(" › ", 1)
            key = where
        else:
            file, where, key = part, "", ""
        short = file if len(file) <= 26 else file[:25] + "…"
        out.append({"file": file, "key": key, "label": short + (f" · {where}" if where else "")})
    return out


templates.env.filters["src_chips"] = _src_chips
templates.env.globals["UNIT_LABELS"] = units.LABELS


# Agents shown in the UI. The full pipeline stays in code (and in the Agent Tracker); the screen shows
# only what is built for the current demo. Override with PPA_VISIBLE_AGENTS=all or a comma list.
PLAIN = {
    "data_entry": ("Reads the client's financial statements, lists every line in a Master Data sheet and links GT's FSA P&L and balance sheet to it.",
                   "Client financials, business plan (Excel, CSV, PDF)"),
}


def visible_agents() -> set[str] | None:
    raw = (config.setting("PPA_VISIBLE_AGENTS", "all") or "").strip()
    return None if raw.lower() == "all" else {x.strip() for x in raw.split(",") if x.strip()}


def agent_board(state: DealState) -> list[dict]:
    agents = active_agents()
    by_name = {a.name: a for a in agents}
    deps = build_graph(agents)
    stage = stages(agents)
    order = topo_order(agents)
    rows = []
    show = visible_agents()
    for name in order:
        if show is not None and name not in show:
            continue
        a = by_name[name]
        st = state.agents.get(name)
        status = st.status if st else ("not_run" if a.built else "not_built")
        rows.append({
            "name": name, "title": a.title, "phase": a.phase, "built": a.built,
            "description": a.description, "stage": stage[name],
            "plain": PLAIN.get(name, (a.description, ""))[0], "reads_plain": PLAIN.get(name, ("", ""))[1],
            "needs": [by_name[u].title for u in sorted(deps[name], key=order.index)],
            "status": status, "last_run": st.last_run if st else None, "started": st.started if st else None,
            "notes": st.notes if st else [], "error": st.error if st else None,
            "open_questions": sum(1 for q in state.questions if q.agent == name and not q.answer),
        })
    return rows


def agent_detail(name: str) -> dict | None:
    """What an agent needs, does and produces, in plain words, for its page under Agents. Inputs that are our
    own configuration (no deal path) are left out: the analyst cannot act on them."""
    from ppa.agents.specs import spec_by_name
    from ppa.intake.about import ROLE_LABEL
    specs = spec_by_name()
    sp = specs.get(name)
    if sp is None:
        return None

    def origin(src: str) -> str:
        kind, _, rest = src.partition(":")
        if kind == "upload":
            return ROLE_LABEL.get(rest, "Client files")
        if kind == "agent":
            return f"{specs[rest].title} agent" if rest in specs else "Another agent"
        return {"analyst": "Your answer", "deal": "Deal details"}.get(kind, "")
    inputs = [{"what": plain(i.what), "from": origin(i.source), "required": i.required}
              for i in sp.inputs if not (i.source == "analyst" and i.path is None) and plain(i.what)]
    return {"purpose": plain(sp.purpose), "does": [x for x in map(plain, sp.responsibilities) if x],
            "inputs": inputs,
            "outputs": [{"what": plain(o.what), "tab": o.tab} for o in sp.outputs if plain(o.what)],
            "checks": [x for x in (plain(c.check) for c in sp.checks) if x], "tabs": sp.tabs}


# The specs are written for us. On the agent's page, how a step is computed is not the reader's concern:
# phrases naming it are cut, and a line that is about our workings alone is left out.
_OURS_CUT = [re.compile(p, re.I) for p in (
    r"\s*\([^()]*\b(?:python|role|seeded|solver)\b[^()]*\)", r"\s+in (?:tested )?python\b",
    r",?\s*seeded and reproducible", r"\bpython\s+")]
_OURS_DROP = re.compile(r"\b(?:python|model call|policy|json|yaml|fsa_id|deal ?state|prompt|llm|schema)\b", re.I)


def plain(text: str) -> str:
    for p in _OURS_CUT:
        text = p.sub("", text)
    return "" if _OURS_DROP.search(text) else text.strip()


def fsa_line_items() -> list[dict]:
    return [{"id": li.id, "label": li.label, "statement": li.statement, "is_subtotal": li.is_subtotal}
            for li in fsa.catalog()]


def fsa_option_labels(state: DealState) -> dict[str, str]:
    seg = state.financials.segment_labels or {}
    out = {"unmapped": "— Not an input (total / unmapped) —", "ignore": "Ignore this line"}
    for li in fsa.catalog():
        out[li.id] = li.label + (f": {seg[li.id]}" if li.id in seg else "") + (" (total: check only)" if li.is_subtotal else "")
    return out


def summary_view(state: DealState, board: list[dict], open_q: list) -> dict:
    """Headline tiles and the stage strip for the workspace."""
    maps = state.mapping_log
    good = sum(1 for m in maps if m.confidence in ("high", "medium"))
    checks = state.financials.checks
    con = state.consideration
    stages: dict[int, list[dict]] = {}
    for a in board:
        stages.setdefault(a["stage"], []).append(a)
    built = [a for a in board if a["built"]]
    fin = state.financials
    return {
        "agent_error": next((STATUS_LABEL[a["status"]] for a in built if a["status"] in ("error", "blocked")), None),
        "sourced": sum(1 for g in (fin.historicals, fin.projections) for per in g.values()
                       for v in per.values() if v.sources),
        "files": len(state.files),
        "mapped_pct": round(100 * good / len(maps)) if maps else None,
        "mapped_n": len(maps),
        "checks_pass": sum(1 for c in checks if c.status == "pass"),
        "checks_fail": sum(1 for c in checks if c.status == "fail"),
        "open_q": len(open_q),
        "blocking_q": sum(1 for q in open_q if q.blocking),
        "price": con.total_excl_contingent.value if con.total_excl_contingent else None,
        "earnout": con.contingent_max.value if con.contingent_max else None,
        "agents_done": sum(1 for a in built if a["status"] == "done"),
        "agents_built": len(built),
        "agents_total": len(board),
        "stages": [{"n": n, "agents": stages[n]} for n in sorted(stages)],
    }


def view_globals(state: DealState) -> dict:
    """What every deal page and evidence fragment needs."""
    return {"state": state, "deal": state.deal,
            "base_label": units.LABELS.get(state.deal.base_unit, state.deal.base_unit),
            "file_names": {f.original_name: f.name for f in state.files} | {f.name: f.name for f in state.files}}


# ---------------------------------------------------------------- deal workspace steps
STEPS = [
    ("documents", "Documents", "file-text"),
    ("workspace", "Workbook", "table-2"),
    ("agents", "Agents", "list-checks"),
]
# reached from an agent's page (Data Entry) and from "See line mapping" links, not from the tabs
HIDDEN_STEPS = {"mapping"}
# the workspace took the place of these steps; links to them still work
MERGED_STEPS = {"run", "statements", "checks", "output"}


def waiting(state: DealState, found: list | None = None) -> dict:
    """What is open on a deal: the agent's questions plus the failed checks, each problem counted once."""
    found = issues.build(state) if found is None else found
    about_checks = {qid for i in found for qid in i.question_ids}
    qs = [q for q in state.questions if not q.answer and q.id not in about_checks]
    open_i = [i for i in found if not i.accepted]
    n = len(qs) + len(open_i)
    blocking = sum(1 for q in qs if q.blocking) + sum(1 for i in open_i if i.blocking)
    label = (f"{n} item{'s' if n != 1 else ''} open" + (f", {blocking} blocking" if blocking else "")) if n else "Nothing open"
    return {"open": n, "blocking": blocking, "label": label, "questions": qs, "issues": open_i}


def not_final(state: DealState, found: list | None = None) -> str | None:
    """Why the final workbook is held back, in one sentence; None when it is ready."""
    w = waiting(state, found)
    if any(i.kind == issues.BALANCE for i in w["issues"]):
        return "the balance sheet does not balance. Fix it, or accept the gap with a reason."
    if w["blocking"]:
        return "a blocking question is open."
    return None


def choose_step(state: DealState, wanted: str = "", running: bool = False) -> str:
    """The step a deal opens on: the one asked for, else where the analyst's attention is needed."""
    if wanted in {k for k, _, _ in STEPS} | HIDDEN_STEPS:
        return wanted
    if wanted in MERGED_STEPS or running:
        return "workspace"
    return "workspace" if state.files else "documents"


def _short_file(name: str, n: int = 32) -> str:
    return name if len(name) <= n else name[: n - 1] + "…"


def _where(ref) -> str:
    if ref.sheet:
        return f"{ref.sheet} {ref.cell or ''}".strip()
    if ref.page:
        from app.evidence import loc_of
        loc = loc_of(ref)
        return f"page {ref.page}" + (f", line {loc.line}" if loc.line else "")
    return ""


def _unsure(ms: list) -> bool:
    return any(m.confidence == "low" and m.method != "user" for m in ms)


def mapping_grid(state: DealState) -> dict:
    """Line mapping as a sheet: the client's lines down (as Master Data has them), years across, and the FSA line
    each one feeds. Lines that feed the same FSA line sit together, with their total under them."""
    fin = state.financials
    periods = fin.periods_actual + fin.periods_estimate
    ids = fsa.by_id()
    seg = fin.segment_labels or {}
    behind, orphans = lines.decisions(state)
    n_at = 0

    def row(label, values, ms, role, fid, heading="", review="") -> dict:
        nonlocal n_at
        n_at += 1
        lead = next((m for m in ms if _unsure([m])), ms[0] if ms else None)
        srcs = [{"mid": m.id, "file": m.source.file, "where": _where(m.source), "pdf": bool(m.source.page),
                 "tip": f"{m.source.file}, {_where(m.source)}"} for m in ms]
        last = next((p for p in reversed(periods) if values.get(p) is not None), None)
        return {"n": n_at, "label": label, "heading": heading, "values": [values.get(p) for p in periods], "ms": ms, "m": lead,
                "role": role, "fid": fid or "unmapped", "sources": srcs, "unsure": _unsure(ms), "period": last,
                "value": values.get(last) if last else None, "decided": any(m.method == "user" for m in ms),
                "why": lead.reasoning if lead else review, "how": METHOD_LABEL.get(lead.method, lead.method) if lead else "",
                "conf": lead.confidence if lead else "", "text": " ".join([label, *(s["file"] for s in srcs)]).lower()}

    sections = [{"key": "pnl", "title": "Profit & loss", "groups": []}, {"key": "bs", "title": "Balance sheet", "groups": []},
                {"key": "unused", "title": "Not added to the FSA: the client's totals, and lines left out", "groups": []}]
    by = {s["key"]: s for s in sections}
    pos = {li.id: i for i, li in enumerate(fsa.catalog())}
    used: dict[str, list] = {}
    rest = []
    for r, ms in zip(fin.master_rows, behind):
        if r.get("role") == "input":
            used.setdefault(r["fsa_id"], []).append((r, ms))
        elif r.get("role") != "reference" and ms:
            rest.append((r, ms))
    for fid in sorted(used, key=lambda f: pos.get(f, 999)):
        li = ids[fid]
        rows = [row(r["label"], r.get("values") or {}, ms, "adjustment" if r.get("adjustment") else "input", fid,
                    r.get("heading") or "", r.get("review") or "") for r, ms in used[fid]]
        sums = [round(sum(v for v in col if v is not None), 6) if any(v is not None for v in col) else None
                for col in zip(*(x["values"] for x in rows))] if len(rows) > 1 else None
        by[li.statement]["groups"].append({"fid": fid, "label": seg.get(fid) or li.label, "rows": rows, "sums": sums,
                                           "period": rows[0]["period"]})
    left = [row(r["label"], r.get("values") or {}, ms, r["role"], ms[0].fsa_id, r.get("heading") or "") for r, ms in rest]
    left += [row(m.source_label, {}, [m], "none", m.fsa_id) for m in orphans]
    if left:
        by["unused"]["groups"].append({"fid": None, "label": "", "rows": left, "sums": None, "period": None})
    all_rows = [x for s in sections for g in s["groups"] for x in g["rows"]]
    return {"periods": periods, "sections": [s for s in sections if s["groups"]], "n": len(all_rows), "n_used": len(all_rows) - len(left),
            "n_unused": len(left), "review": [x for x in all_rows if x["unsure"]], "n_decided": sum(1 for x in all_rows if x["decided"])}


CHECK_KINDS = {
    "bal": ("Total assets must equal equity + liabilities.", "Equity + liabilities", "Total assets"),
    "sub": ("The FSA total rebuilt from the mapped lines must equal the client's own figure.", "Client's figure", "Rebuilt from lines"),
    "src": ("A total printed in the client's file must equal the lines above it.", "Lines added up", "Printed total"),
    "per": ("The years run in order, with no gaps.", "Expected", "Found"),
}
_KIND_ORDER = {"bal": 0, "sub": 1, "src": 2, "per": 3}


def check_groups(state: DealState, base_label: str) -> dict:
    """Checks grouped by what they test (one group per line, all its years), failed groups first."""
    groups: dict[str, dict] = {}
    for c in state.financials.checks:
        kind = c.id.split(":", 1)[0]
        key = c.id.rsplit(":", 1)[0] if c.period and c.id.endswith(":" + c.period) else c.id
        g = groups.get(key)
        if g is None:
            rule, exp_label, act_label = CHECK_KINDS.get(kind, ("", "Expected", "Found"))
            title = c.name
            if kind == "src":
                lab = re.search(r"'([^']+)'", c.message)
                parts = key.split(":", 1)[-1].split("|")
                where = parts[0] + (f" › {parts[1]}" if len(parts) > 1 and not re.fullmatch(r"p\d+", parts[1])
                                    else (f" p.{parts[1][1:]}" if len(parts) > 1 else ""))
                title = f"{lab.group(1) if lab else 'Client total'} adds up"
                g_where = where
            else:
                g_where = ""
            g = groups[key] = {"key": key, "kind": kind, "title": title, "where": g_where, "rule": rule,
                               "exp_label": exp_label, "act_label": act_label, "rows": [], "status": "pass",
                               "unit": "source units" if kind == "src" else base_label, "message": c.message}
        g["rows"].append(c)
        if c.status == "fail" or (c.status == "warn" and g["status"] == "pass"):
            g["status"] = c.status
            g["message"] = c.message
    for g in groups.values():
        g["rows"].sort(key=lambda c: c.period or "")
        bad = [c for c in g["rows"] if c.status != "pass"]
        periods = [c.period for c in g["rows"] if c.period]
        g["periods"] = (periods[0] if len(periods) == 1 else f"{periods[0]}–{periods[-1]}") if periods else ""
        g["has_numbers"] = any(c.expected is not None or c.actual is not None for c in g["rows"])
        if bad and len(g["rows"]) > 1:
            worst = max((abs(c.diff or 0) for c in bad), default=0)
            g["result"] = (f"Off in {len(bad)} of {len(g['rows'])} years"
                           + (f", by up to {_num(worst, 2)} {g['unit']}" if worst else "") + ".")
        elif bad:
            g["result"] = bad[0].message
        else:
            g["result"] = (f"Equal in all {len(g['rows'])} years." if len(g["rows"]) > 1 else
                           (g["rows"][0].message or "Passed."))
    ordered = sorted(groups.values(), key=lambda g: (_KIND_ORDER.get(g["kind"], 9), g["title"]))
    return {"failed": [g for g in ordered if g["status"] != "pass"],
            "passed": [g for g in ordered if g["status"] == "pass"],
            "n_checks": len(state.financials.checks)}


def run_steps(state: DealState, running: bool, summary: dict, checks: dict, qs: dict, base_label: str) -> list[dict]:
    """The Data Entry agent's work as a chain of steps: what it did, on what, with what result."""
    de = state.agents.get("data_entry")
    ran = bool(de and de.last_run) and not running
    files = [f for f in state.files if f.role != "template"]
    fin = state.financials
    kinds: dict[str, int] = {}
    for f in files:
        kinds[{"excel": "Excel", "csv": "CSV", "pdf": "PDF", "word": "Word", "html": "HTML"}.get(f.kind, f.kind)] = \
            kinds.get({"excel": "Excel", "csv": "CSV", "pdf": "PDF", "word": "Word", "html": "HTML"}.get(f.kind, f.kind), 0) + 1
    steps = [{
        "icon": "file-text", "label": "Profile the files",
        "status": "complete" if files else "pending",
        "desc": (f"{len(files)} file{'s' if len(files) != 1 else ''} ({', '.join(f'{n} {k}' for k, n in kinds.items())}): "
                 "units, years and what each page or sheet holds." if files else "Upload the client's files first."),
        "chips": [{"text": _short_file(f.original_name, 40)} for f in files[:4]]
                 + ([{"text": f"+{len(files) - 4} more"}] if len(files) > 4 else []),
    }]
    if not ran:
        pend = "Runs with the agent." if not running else "Running now: this fills in when the run finishes."
        for icon_, label in [("scan-text", "Read the tables"), ("arrow-left-right", "Map lines to the FSA"),
                             ("scale", "Convert units"), ("list-checks", "Run the checks"),
                             ("file-check", "Fill the FSA template")]:
            steps.append({"icon": icon_, "label": label, "status": "pending", "desc": pend, "chips": []})
        return steps
    rows = sum(int(t.get("rows") or 0) for t in fin.tables)
    years = []
    if fin.periods_actual:
        years.append(f"actuals {fin.periods_actual[0]}–{fin.periods_actual[-1]}")
    if fin.periods_estimate:
        years.append(f"projections {fin.periods_estimate[0]}–{fin.periods_estimate[-1]}")
    steps.append({"icon": "scan-text", "label": "Read the tables", "status": "complete" if fin.tables else "warn",
                  "desc": (f"{len(fin.tables)} table{'s' if len(fin.tables) != 1 else ''}, {rows} rows"
                           + (f"; {', '.join(years)}." if years else ".")) if fin.tables
                          else "No financial tables with year columns were found.", "chips": []})
    low = len(mapping_grid(state)["review"])
    steps.append({"icon": "arrow-left-right", "label": "Map lines to the FSA", "status": "warn" if low else "complete",
                  "desc": (f"{summary['mapped_n']} client lines mapped, {summary['mapped_pct']}% with high or medium confidence."
                           if summary["mapped_n"] else "No lines mapped."),
                  "chips": [{"text": f"{low} line{'s' if low != 1 else ''} to review", "href": "?step=mapping&tab=review"}] if low else []})
    found = sorted({units.LABELS.get(t.get("unit") or "", t.get("unit") or "") for t in fin.tables if t.get("unit")})
    unit_q = [q for q in state.questions if not q.answer and ":unit:" in q.id]
    steps.append({"icon": "scale", "label": "Convert units", "status": "warn" if unit_q else "complete",
                  "desc": ("A table has no unit caption: answer the question above. " if unit_q else "")
                          + (f"Read in {', '.join(found)}; written in {base_label}." if found else f"Written in {base_label}."),
                  "chips": []})
    nf, npass = len(checks["failed"]), len(checks["passed"])
    steps.append({"icon": "list-checks", "label": "Run the checks", "status": "warn" if nf else "complete",
                  "desc": f"{npass} passed, {nf} failed ({checks['n_checks']} individual checks).", "chips": []})
    if state.output_workbook:
        r = state.output_report or {}
        draft = qs["blocking"] > 0
        steps.append({"icon": "file-check", "label": "Fill the FSA template", "status": "warn" if draft else "complete",
                      "desc": (r.get("summary") or "The FSA workbook was written.")
                              + (" It stays a draft until the blocking item above is settled." if draft else ""),
                      "chips": []})
    else:
        steps.append({"icon": "file-check", "label": "Fill the FSA template",
                      "status": "error" if de and de.status == "error" else "pending",
                      "desc": "No workbook was written." if de and de.status in ("error", "blocked") else "Runs with the agent.",
                      "chips": []})
    return steps


def cell_refs(state: DealState) -> dict:
    """(fsa id, period) -> "sheet!cell" in the output workbook, for "show in the sheet" buttons."""
    from app.sheet import open_workbook
    wb = open_workbook(state)
    return wb.refs if wb else {}


def workspace_context(state: DealState) -> dict:
    from app.evidence import doc_counts
    found = issues.build(state)
    qs = waiting(state, found)
    open_q = qs["questions"]
    board = agent_board(state)
    g = view_globals(state)
    base_label = units.LABELS.get(state.deal.base_unit, state.deal.base_unit)
    running = runner.is_running(state.deal.id)
    summary = summary_view(state, board, open_q)
    checks = check_groups(state, base_label)
    grid = mapping_grid(state)
    de = state.agents.get("data_entry")
    return {
        **g,
        "steps": STEPS, "qs": qs, "checks": checks,
        "has_run": bool(de and de.last_run),
        "run_steps": run_steps(state, running, summary, checks, qs, base_label),
        "grid": grid, "review": {"review": grid["review"], "unit": base_label},
        "doc_counts": doc_counts(state),
        "summary": summary,
        "issues_open": qs["issues"], "issues_accepted": [i for i in found if i.accepted],
        "not_final": not_final(state, found),
        "agent_titles": {a["name"]: a["title"] for a in board},
        "state": state, "deal": state.deal, "running": running,
        "board": board,
        "open_questions": sorted(open_q, key=lambda q: (not q.blocking, q.agent)),
        "answered_questions": [q for q in state.questions if q.answer and not q.answer.startswith(issues.ACCEPTED)],
        "line_items": fsa_line_items(),
        "fsa_labels": fsa_option_labels(state),
        "base_label": base_label,
        "cell_refs": cell_refs(state),
        "moved_edits": [e for e in state.figure_edits if edits.moved(e) or not e.applied],
    }


UNIT_LABELS = units.LABELS


def fsa_view(state: DealState) -> dict:
    """FSA P&L / BS grids for the preview: inputs from state, subtotals recomputed in Python."""
    fin = state.financials
    periods = fin.periods_actual + fin.periods_estimate
    if not periods:
        return {}
    per_period = {p: {fid: v[p].value for fid, v in {**fin.historicals}.items() if p in v} for p in periods}
    for fid, v in fin.projections.items():
        for p, val in v.items():
            per_period.setdefault(p, {})[fid] = val.value
    subtotals = {p: fsa.compute_subtotals(vals) for p, vals in per_period.items()}
    view = {}
    for stmt in ("pnl", "bs"):
        rows = []
        for li in fsa.items(stmt):
            series = {**fin.historicals.get(li.id, {}), **fin.projections.get(li.id, {})}
            cells = []
            for p in periods:
                if li.is_subtotal:
                    has_any = bool(per_period.get(p)) and any(
                        fsa.by_id()[k].statement == stmt for k in per_period.get(p, {}))
                    cells.append({"v": subtotals[p].get(li.id) if has_any else None, "tip": "formula"})
                else:
                    v = series.get(p)
                    src = v.sources[0] if v and v.sources else None
                    tip = ""
                    if src:
                        tip = f"{src.file}{' › ' + src.sheet if src.sheet else ''} {src.cell or ''}".strip()
                        if v.reasoning:
                            tip += f" · {v.reasoning}"
                    cells.append({"v": v.value if v else None, "tip": tip,
                                  "conf": v.confidence if v else None})
            if li.is_subtotal or any(c["v"] is not None for c in cells):
                name = (fin.segment_labels or {}).get(li.id)
                rows.append({"fid": li.id, "label": name or li.label, "gt_label": li.label if name else None,
                             "sub": li.is_subtotal, "cells": cells})
        if any(not r["sub"] for r in rows):
            view[stmt] = rows
    bal = [round(subtotals[p].get("total_assets", 0) - subtotals[p].get("total_equity_and_liabilities", 0), 3)
           for p in periods]
    return {"periods": periods, "unit": units.LABELS.get(fin.unit or "", fin.unit), "grids": view,
            "balance": bal}


def question_links(state: DealState) -> dict[str, str]:
    """Question -> evidence fragment URL, where the question is about one figure or one client line."""
    out = {}
    ids = fsa.by_id()
    for q in state.questions:
        parts = q.field_path.split(".")
        base = f"/deals/{state.deal.id}/evidence"
        if parts[0] == "financials" and len(parts) == 3 and parts[1] in ids:
            out[q.id] = f"{base}/cell?fid={parts[1]}&period={quote(parts[2], safe='')}"
        elif q.field_path.startswith("mapping_log."):
            out[q.id] = f"{base}/mapping?mid={quote(q.field_path[len('mapping_log.'):], safe='')}"
        elif q.field_path.startswith("financials.checks.src:"):
            key = q.field_path[len("financials.checks.src:"):].rsplit(":", 1)[0]
            if any(m.id == key for m in state.mapping_log):
                out[q.id] = f"{base}/mapping?mid={quote(key, safe='')}"
    return out


def _check_links(state: DealState, names: dict[str, str]) -> dict[str, str]:
    out = {}
    for c in state.financials.checks:
        if c.id.startswith("src:"):
            key = c.id[4:].rsplit(":", 1)[0] if c.period else c.id[4:]
            stored = names.get(key.split("|", 1)[0])
            if stored:
                out[c.id] = f"/deals/{state.deal.id}/docs/{quote(stored, safe='')}?focus={quote(key, safe='')}"
    return out
