"""What each table in a client file is, whose it is, and which columns hold money: one model reply per file.

The readers (tables.py, customers.py) find the tables and take every figure; this module only decides which tables
and columns may be used. A reading is kept on disk with the file's content as its key, so the agents that share a
file (Data Entry, Customer, discount rate) act on the same answer and it is asked for once.

The model can be wrong with high confidence, so code overrules it where it can: quoted evidence must be in the
input, a statement must have statement lines, and a money column's heading must not name a quantity.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Literal

from openpyxl.utils import column_index_from_string, get_column_letter
from pydantic import BaseModel, Field

from ppa import config
from ppa.intake import names, pdf_cache
from ppa.intake.periods import parse_period
from ppa.intake.tables import SourceTable, parse_number

PROMPT = Path(__file__).with_name("reading_prompt.md")
Content = Literal["pnl", "bs", "cashflow", "notes", "segments", "projections", "assumptions", "customer_revenue",
                  "order_book", "workforce", "fixed_asset_register", "other_cost", "spa", "deal_statement", "contract",
                  "tax_report", "business_profile", "market_data", "cover", "other"]
STATEMENTS = {"pnl", "bs", "projections", "cashflow", "notes", "segments"}
FIRST, LAST, NAMES, CALL_CHARS = 15, 5, 200, 14000
HEAD_ROWS, CELLS, MAX_COLUMNS = 8, 30, 250      # every column is shown in the first rows, where headings are


class ColumnMeaning(BaseModel):
    column: str = Field(max_length=12, description="Column letter as given")
    measure: Literal["money", "quantity", "rate", "percent", "count", "identifier", "name", "category", "other"]
    unit: str | None = Field(default=None, max_length=40)
    period: str | None = Field(default=None, max_length=30)
    basis: Literal["net_of_tax", "gross_of_tax", "not_stated"] | None = None


class TableReading(BaseModel):
    table: int = Field(description="Table number from the input")
    content: Content
    entity: str | None = Field(default=None, max_length=120, description="Company whose figures these are, as printed")
    owner: Literal["target", "other_company", "not_stated"]
    row_is: str = Field(max_length=60, description="What one row is, e.g. 'a customer', 'a statement line'")
    columns: list[ColumnMeaning] = []
    total_rows: list[int] = []
    not_counted_rows: list[int] = []
    evidence: str = Field(max_length=200)
    confidence: Literal["high", "medium", "low"]


class FileReading(BaseModel):
    several_companies: bool
    tables: list[TableReading]


class Reading(BaseModel):
    """The checked answer for one table."""
    reading: TableReading
    several_companies: bool = False
    quoted: bool = True           # the evidence is in what the model was shown
    named: bool = False          # the company given is printed in the text the model was shown


def enabled() -> bool:
    return str(config.setting("PPA_TABLE_CHECK", "on")).strip().lower() not in ("off", "false", "0", "no")


def ref(t: SourceTable) -> str:
    """A sheet, or one table of a PDF page: a page can hold two (a P&L and its segment split)."""
    return t.sheet or f"p{t.page}{t.part} {t.rows[0].key.rsplit('|', 1)[-1]}"


def is_checked(t: SourceTable) -> bool:
    """Notes to the accounts and cash flow pages of a PDF are not sent: a note is only ever used through the face
    line it breaks down, which is checked, and nothing is taken from a cash flow statement."""
    return bool(t.sheet) or t.classification not in ("notes", "cashflow")


def _show(v) -> str:
    if isinstance(v, float):
        return f"{v:.10g}"
    return re.sub(r"\s+", " ", str(v)).strip()[:40]


def _sheet_text(name: str, grid: list[list]) -> str | None:
    rows = [(i, r) for i, r in enumerate(grid, 1) if any(v not in (None, "") for v in r)]
    if not any(parse_number(v) is not None for _, r in rows for v in r):
        return None                                  # no figures: nothing here could be used
    shown = rows if len(rows) <= FIRST + LAST else rows[:FIRST] + rows[-LAST:]
    out = []
    for k, (i, r) in enumerate(shown):
        if k == FIRST and len(rows) > FIRST + LAST:
            names = [f"{j}: {label}" for j, x in rows[FIRST:-LAST]
                     if (label := next((_show(v) for v in x if isinstance(v, str) and parse_number(v) is None
                                        and len(v.strip()) > 3), None))]
            out.append("... rows between, names only: " + "; ".join(names[:NAMES])
                       + (f"; and {len(names) - NAMES} more" if len(names) > NAMES else ""))
        upto = MAX_COLUMNS if k < HEAD_ROWS else CELLS
        cells = [f"{get_column_letter(c + 1)}={_show(v)}" for c, v in enumerate(r[:upto]) if v not in (None, "")]
        cut = sum(1 for v in r[upto:] if v not in (None, ""))
        out.append(f"row {i} | " + " | ".join(cells) + (f" | ({cut} more cells to the right not shown)" if cut else ""))
    return f"sheet '{name}'\n" + "\n".join(out)


def _page_text(t: SourceTable) -> str:
    rows = list(enumerate(t.rows, 1))
    shown = rows if len(rows) <= FIRST + LAST else rows[:FIRST] + rows[-LAST:]
    lines = [f"row {i} | {r.label[:80]} | " + " | ".join(f"{p}={v:.10g}" for p, v in r.values.items())
             for i, r in shown]
    return (f"page {t.page}, titled '{t.title[:120]}', unit: {t.unit_evidence or t.unit or 'not stated'}\n"
            f"Printed above it:\n{t.context or t.title}\nRows:\n" + "\n".join(lines))


def _blocks(path: Path, tables: list[SourceTable]) -> list[tuple[str, str]]:
    """(ref, text) for every table worth asking about. Notes to the accounts are read with their statement."""
    if path.suffix.lower() == ".pdf":
        return [(ref(t), _page_text(t)) for t in tables if is_checked(t)]
    from ppa.intake.customers import load_grids
    return [(name, text) for name, grid in load_grids(path).items() if (text := _sheet_text(name, grid))]


_MODEL_SETTINGS = ("LLM_PROVIDER", "LLM_MODEL", "LLM_MODEL_MAPPING", "AZURE_OPENAI_DEPLOYMENT",
                   "AZURE_OPENAI_DEPLOYMENT_MAPPING", "OPENAI_COMPAT_BASE_URL")


def read_file(path: Path, name: str, tables: list[SourceTable], llm, agent: str, cwd: Path,
              log=lambda m: None) -> dict[str, Reading]:
    """{sheet name or table ref: Reading}. Raises LLMError when the model gives no usable answer; nothing is kept
    then, and the caller holds the file rather than guess from keywords. {} when the check is switched off.

    Kept under everything that shapes the answer: the file, the exact prompts, the answer's schema, the provider
    and model, and the code that reads the file. The log says whether the model was asked or an earlier answer
    was reused, and where that exchange is written."""
    if llm is None or not enabled():
        return {}
    here = Path(__file__).resolve().parent
    code = tuple(str(here / f) for f in ("reading.py", "tables.py", "columns.py", "customers.py"))
    calls = _prompts(_blocks(path, tables), name)
    shape = json.dumps([[text for _, text in calls], PROMPT.read_text(encoding="utf-8"), FileReading.model_json_schema(),
                        [str(config.setting(k, "") or "") for k in _MODEL_SETTINGS]], sort_keys=True)
    asked = []

    def ask():
        asked.append(1)
        return _ask(calls, name, llm, agent, cwd)
    got = pdf_cache.cached("reading", path, f"{name}|{hashlib.sha256(shape.encode()).hexdigest()}", code, ask)
    log(f"what the tables are in {name}: {'asked' if asked else 'reused an earlier answer'}; "
        f"exchange: {'; '.join(got['exchanges']) or 'none needed'}")
    return {k: Reading.model_validate(v) for k, v in got["tables"].items()}


def _prompts(blocks: list[tuple[str, str]], name: str) -> list[tuple[list[str], str]]:
    """[(table refs, prompt)]: small tables share a call."""
    parts: list[list[tuple[str, str]]] = []
    for b in blocks:
        if parts and sum(len(x) for _, x in parts[-1]) + len(b[1]) <= CALL_CHARS:
            parts[-1].append(b)
        else:
            parts.append([b])
    # the deal form's target name is left out: it is often a nickname, and the SPA Reader corrects it mid-run,
    # which would give two agents different answers for one file
    return [([r for r, _ in part],
             f"File: {name}\nAll tables in this file: {'; '.join(r for r, _ in blocks)[:1500]}\n\n"
             + "\n\n".join(f"## Table {i}: {x}" for i, (_, x) in enumerate(part, 1))) for part in parts]


def _ask(calls: list[tuple[list[str], str]], name: str, llm, agent: str, cwd: Path) -> dict:
    from ppa.llm.provider import LLMError, LLMRequest
    out: dict[str, dict] = {}
    exchanges = []
    for k, (refs, text) in enumerate(calls, 1):
        req = LLMRequest(agent=agent, purpose=f"what the tables are · {name} ({k}/{len(calls)})", role="mapping",
                         system_prompt_file=PROMPT, user_content=text, schema=FileReading, cwd=cwd)
        res = llm.complete(req)
        exchanges.append(f"{cwd.as_posix()}/exchanges/{req.call_id}-{res.attempts}.json")
        by_no = {r.table: r for r in res.data.tables}
        if missing := [r for i, r in enumerate(refs, 1) if i not in by_no]:
            raise LLMError(f"no answer for {', '.join(missing)} in {name}")
        for i, r in enumerate(refs, 1):
            out[r] = Reading(reading=by_no[i], several_companies=res.data.several_companies,
                             named=_printed(by_no[i].entity, text.split("\n\n", 1)[-1]),
                             quoted=quoted(by_no[i].evidence, text)).model_dump()
    several = any(v["several_companies"] for v in out.values())
    for v in out.values():
        v["several_companies"] = several
    return {"tables": out, "exchanges": exchanges}


def quoted(evidence: str, text: str) -> bool:
    """Whether the words given as evidence are printed in the text. Several short quotes may be given together, and a
    long heading may be broken up by its neighbours on the page: most of its three-word runs must still be there."""
    def plain(x: str) -> str:
        return re.sub(r"\W+", " ", x).strip().lower()
    body = f" {plain(text)} "

    def found(piece: str) -> bool:
        if f" {piece} " in body:
            return True
        words = piece.split()
        runs = [" ".join(words[i:i + 3]) for i in range(len(words) - 2)]
        return len(words) >= 6 and sum(f" {r} " in body for r in runs) >= 0.75 * len(runs)
    # headings quoted together ("store_id | store_name | net_sales_inr") are each checked on their own: in the
    # file they may sit apart, with other columns between them
    pieces = [p for p in (plain(x) for x in re.split(r";|\.\.\.|…|\n|\|", evidence or "")) if p]
    return bool(pieces) and all(found(p) for p in pieces)


def _printed(name: str | None, text: str) -> bool:
    def plain(x):
        return f" {re.sub(r'[^a-z0-9]+', ' ', x.lower()).strip()} "
    return bool(name) and len(plain(name)) > 2 and plain(name) in plain(text)


# --------------------------------------------------------------------------------- which company is the target
def _name(x: str) -> list[str]:
    """The words of a company name without its form, "the", or the words that say the accounts are consolidated."""
    toks = names.tokens(re.sub(r"\b(and|&|with)\s+its\s+subsidiar.*$", "", x or "", flags=re.I))
    while len(toks) > 1 and toks[-1] in {"group", *names.JURIS.values()}:
        toks.pop()
    return toks


def _match(printed: str, typed: str) -> int:
    """2: the same name, or one is the other's initials. 1: the printed name starts with the typed one ("Acme" for
    "Acme Paper Ltd"), unless what follows makes it a holding company. 0: not clear."""
    a, b = _name(printed), _name(typed)
    if not a or not b:
        return 0
    ka, kb = " ".join(a), " ".join(b)
    if names.compact(ka) == names.compact(kb):
        return 2
    for long, short in ((ka, kb), (kb, ka)):
        if len(short) >= 3 and " " not in short and " " in long and names.initials(long) == short:
            return 2
    return int(a[:len(b)] == b and not set(a[len(b):]) & names.GROUP)


def company_of(readings) -> str:
    """The company most of a file's tables are printed for; "" when none is named."""
    found: list[list[str]] = []
    for r in readings:
        if r.named and r.reading.owner != "other_company":
            same = next((g for g in found if _match(r.reading.entity, g[0]) == 2), None)
            same.append(r.reading.entity) if same else found.append([r.reading.entity])
    return max(found, key=len)[0] if found else ""


def target_files(state, files: dict[str, tuple[str, str]], agent: str, notes: list[str],
                 questions: list | None = None) -> set[str]:
    """Which of the files an agent read are the target's: files is {stored name: (name shown, company printed)}.

    The model reads one file at a time, so the buyer's own accounts come back as 'the company this file is about'.
    Only the names across files, and the deal, show it. The deal's names are read as they stand when the agent
    starts; they are left out of the agents' declared inputs because nothing should wait for them. What the names
    do not settle is held and asked about."""
    from ppa.state.models import Question
    answers = {q.id: q.answer for q in state.questions if q.answer}
    groups: list[str] = []                                   # one printed name per company
    of: dict[str, str] = {}
    for f, (_, company) in files.items():
        if company:
            of[f] = next((g for g in groups if _match(company, g) == 2), company)
            if of[f] not in groups:
                groups.append(of[f])
    to_target = {g: _match(g, state.deal.target) for g in groups}
    to_buyer = {g: _match(g, state.deal.acquirer) for g in groups}

    def ask(**kw):
        if questions is not None and kw["id"] not in answers:
            questions.append(Question(agent=agent, field_path="files", **kw))

    def clear(score, other):
        top = max((score[g] for g in groups if score[g] > other[g]), default=0)
        best = [g for g in groups if score[g] == top and score[g] > other[g]]
        return best[0] if len(best) == 1 else None
    buyer = clear(to_buyer, to_target)
    rest = [g for g in groups if g != buyer]
    which = [q.answer for q in state.questions if q.answer and q.id.startswith("reading:target_company:")]
    target = next((g for a in which for g in rest if _match(g, a) == 2), None) or clear(to_target, to_buyer)
    if target is None and len(rest) == 1:
        target = rest[0]
        shown = ", ".join(files[f][0] for f in files if of.get(f) == target)
        if state.deal.target:
            notes.append(f"{shown}: in the name of {target}; assumed to be the target's.")
    if target is None and len(rest) > 1:
        notes.append(f"{', '.join(files[f][0] for f in files if of.get(f) != buyer)}: not used until the target is "
                     f"known: they are in the names of {', '.join(rest)}.")
        ask(id=f"reading:target_company:{agent}", blocking=True, options=rest, text="Which company is the target?")
        return set()
    out = set()
    for f, (shown, _) in files.items():
        company = of.get(f)
        if company in (None, target):
            out.add(f)
        elif company == buyer and target is not None:
            notes.append(f"{shown}: not used: its figures belong to {company}, the acquirer.")
        else:                                                # a former name, a subsidiary, or only the buyer's file
            qid = question_id("company", f, company)
            if answers.get(qid) == USE:
                out.add(f)
                continue
            notes.append(f"{shown}: not used: its figures are in the name of {company}.")
            ask(id=qid, options=[USE, LEAVE], text=f"{shown} was not used: its figures are in the name of {company}. "
                                                   "Is it the target's own?")
    return out


def ownership(r: Reading) -> tuple[str, str]:
    """('use' | 'leave' | 'hold', why). A file about one company needs no name on every sheet."""
    x = r.reading
    if x.owner == "other_company":
        return "leave", f"its figures belong to {x.entity or 'another company'}"
    if x.owner == "not_stated" and r.several_companies:
        return "hold", "the file covers several companies and does not say whose figures these are"
    if x.confidence == "low" or not r.quoted:
        return "hold", "it is not clear what this table is"
    return "use", ""


def column_verdict(r: Reading, used: set[str]) -> tuple[set[str], set[str]]:
    """Of the column letters a reader took figures from: (not to be used, not answered for).

    Only a column the model calls money may be used; with tax in it, only when the table does not also give the
    year without. A column the model said nothing about holds the table: silence is not an answer."""
    by = {c.column.strip().upper(): c for c in r.reading.columns}

    def year(c):
        p = parse_period(c.period) if c.period else None
        return p.fy if p else (c.period or "").strip().lower()
    net = {year(c) for c in by.values() if c.measure == "money" and c.basis == "net_of_tax" and year(c)}
    bad = {c for c in used if c in by and (by[c].measure != "money"
                                           or by[c].basis == "gross_of_tax" and year(by[c]) in net)}
    return bad, {c for c in used if c not in by}


# --------------------------------------------------------------------------------- customer revenue
USE, LEAVE = "Yes, use it", "No, leave it out"


def question_id(*parts: str) -> str:
    return "reading:" + hashlib.sha1("|".join(parts).encode()).hexdigest()[:12]


def customer_sheets(state, record, ctx, agent: str, notes: list[str], questions: list | None = None):
    """Which sheets of a file hold revenue by customer: (sheets or None for all, {sheet: Reading}), or None when the
    file holds none that may be used. A sheet the user typed as a customer list is always read. When the model
    cannot say, the file is held, also one tagged as a customer list: that tag usually comes from its filename."""
    from ppa.llm.provider import LLMError, PolicyDenied
    from ppa.state.models import Question
    answers = {q.id: q.answer for q in state.questions if q.answer}

    def settled(where: str, why: str) -> bool:
        """True when the user has said to use it; else it is held, noted, and asked about once."""
        qid = question_id("customers", record.name, where)
        if answers.get(qid) == USE:
            return True
        notes.append(f"{where}: customer revenue not used: {why}.")
        if questions is not None and qid not in answers:
            questions.append(Question(id=qid, agent=agent, field_path="files", blocking=False, options=[USE, LEAVE],
                                      text=f"{where} was not used: {why}. Does it show the target's sales by customer?"))
        return False
    mine = {s.name: s.classification for s in record.sheets if s.classification_overridden}
    chosen = [n for n, c in mine.items() if c == "customer_list"]
    try:
        got = read_file(ctx.inputs.path(record.name), record.original_name, [], ctx.llm, agent,
                        ctx.llm_dir(agent, "tables_" + re.sub(r"[^A-Za-z0-9]+", "_", record.name)[:50]), ctx.log)
    except (LLMError, PolicyDenied) as exc:
        ctx.log(f"{record.original_name}: {str(exc)[:200]}")
        if chosen:
            return chosen, {}
        if record.role == "customer_list" and settled(record.original_name, "what it holds could not be confirmed"):
            return None, {}
        return None
    if not got:                                              # the check is switched off
        if record.role == "customer_list":
            return None, {}
        by_keyword = [s.name for s in record.sheets if s.classification == "customer_list"]
        return (by_keyword, {}) if by_keyword else None
    sheets = list(chosen)
    for n, r in got.items():
        if n in mine or r.reading.content != "customer_revenue":
            continue
        use, why = ownership(r)
        if use == "leave":
            notes.append(f"{record.original_name} › {n}: customer revenue not used: {why}.")
        elif use == "use" or settled(f"{record.original_name} › {n}", why):
            sheets.append(n)
    return (sheets, {n: got[n] for n in sheets if n in got and n not in mine}) if sheets else None


def customer_skips(checked: dict[str, Reading]) -> dict:
    """Keyword arguments for read_customer_file: columns that are not amounts, rows that are not customers. A rate
    column stays (it converts the amounts beside it); the reader never takes it for an amount."""
    cols, rows = {}, {}
    for sheet, r in checked.items():
        letters = {c.column.strip().upper() for c in r.reading.columns if re.fullmatch(r"[A-Za-z]{1,3}", c.column.strip())
                   and c.measure not in ("identifier", "name", "category", "rate")}
        cols[sheet] = {column_index_from_string(c) - 1 for c in column_verdict(r, letters)[0]}
        rows[sheet] = set(r.reading.not_counted_rows)
    return {"skip_columns": cols, "skip_rows": rows} if checked else {}


def unchecked_columns(checked: dict[str, Reading], read) -> list[str]:
    """'Sheet column E' for each column customer amounts were taken from that the model did not call money."""
    out = set()
    for row in read.rows:
        r = checked.get(row.sheet)
        if r is None:
            continue
        used = {m.group(1) for c in row.cells.values() if (m := re.search(r"(?:^|!)([A-Z]{1,3})\d+$", c))}
        bad, silent = column_verdict(r, used)
        out |= {f"{row.sheet} column {c}" for c in bad | silent}
    return sorted(out)
