"""Failed checks as problems the analyst can settle.

One wrong or missing line fails several checks at once: EBITDA, then EBIT, PBT and PAT; or both balance sheet
totals and the balance itself. build() groups them, so each problem is one item with:
  * the gap per year, and where the client's own total sits (file, sheet and cell, or page and line)
  * a suggested fix, but only with evidence: the change is tried on the figures, and it is offered only when it
    closes the gap in every failing year and breaks no other check. Otherwise it says what looks missing.
  * the acceptance, if the analyst accepted the gap with a reason. An acceptance covers the gap it was given
    for: if the gap changes, the problem is open again.
All arithmetic is plain Python; no model is involved.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from ppa.intake import fsa, reconcile, units
from ppa.state import edits, lines
from ppa.state.models import CheckAcceptance, CheckResult, DealState, SourceRef

QUESTION = "data_entry:check:"
ACCEPTED = "Accepted: "
BALANCE = "balance"


@dataclass
class Gap:
    period: str
    expected: float | None
    actual: float | None
    diff: float | None
    ref: SourceRef | None = None            # where the client's own total is


@dataclass
class Fix:
    kind: str                               # undo | flip | map | drop | move
    text: str
    button: str
    row: str = ""                           # client line
    mids: list[str] = field(default_factory=list)      # mapping decisions to change
    fits: list[str] = field(default_factory=list)      # FSA lines that close the gap (map / move)
    figures: list[tuple[str, str, float]] = field(default_factory=list)    # flip: (fsa id, year, new figure)
    edit_id: str = ""

    @property
    def sig(self) -> str:
        """Sent back with the button, so a fix is applied only if it is still the one that was shown."""
        return "|".join([self.kind, self.row, self.edit_id, *self.mids])


@dataclass
class Part:
    """One total that differs from the client's own figure."""
    fid: str
    label: str
    gaps: list[Gap]
    carried: list[str] = field(default_factory=list)   # totals below it that only repeat this gap
    file_gap: bool = False                              # the client's own lines miss this total by the same amount
    fix: Fix | None = None
    missing: list[str] = field(default_factory=list)   # FSA lines with figures in other years but not in these
    zero: list[str] = field(default_factory=list)      # client cost / income lines shown as zero in these years
    unused: list[str] = field(default_factory=list)    # client lines in this statement that feed nothing


@dataclass
class Issue:
    key: str
    kind: str                               # balance | total | client_total | years
    title: str
    gaps: list[Gap]
    unit: str = ""
    fid: str | None = None
    blocking: bool = False
    parts: list[Part] = field(default_factory=list)
    fix: Fix | None = None                  # one change that settles the whole problem
    message: str = ""
    default_reason: str = ""
    where: str = ""
    check_ids: set[str] = field(default_factory=set)
    question_ids: set[str] = field(default_factory=set)
    accepted: CheckAcceptance | None = None
    lapsed: CheckAcceptance | None = None   # accepted before, for a different gap

    @property
    def signature(self) -> dict[str, float]:
        return {g.period: round(g.diff or 0.0, 4) for g in self.gaps}

    @property
    def fixes(self) -> list[tuple[int, Fix]]:
        """(index, fix): -1 settles everything, 0.. one part."""
        return ([(-1, self.fix)] if self.fix else []) + [(i, p.fix) for i, p in enumerate(self.parts) if p.fix]


# ----------------------------------------------------------------------------- where the client's total is
_WHERE_PDF = re.compile(r"^(?P<file>.+?) p\.(?P<page>\d+)(?: (?P<cell>p\d+ line \d+))?$")
_CELL = re.compile(r"^[A-Z]{1,3}\d+$")


def client_ref(check: CheckResult) -> SourceRef | None:
    """The client's own total for this check and year, from the location the agent recorded."""
    if check.source:
        return check.source
    if not check.id.startswith("sub:"):
        return None
    where = edits.client_where(check).strip()
    if " › " in where:
        file, rest = where.split(" › ", 1)
        sheet, _, cell = rest.rpartition(" ")
        return SourceRef(file=file, sheet=sheet, cell=cell) if sheet and _CELL.match(cell) else SourceRef(file=file, sheet=rest)
    m = _WHERE_PDF.match(where)
    return SourceRef(file=m["file"], page=int(m["page"]), cell=m["cell"]) if m else None


# ----------------------------------------------------------------------------- grouping
def _fails(state: DealState, prefix: str) -> dict[str, dict[str, CheckResult]]:
    """{what is tested: {period: failed check}}"""
    out: dict[str, dict[str, CheckResult]] = {}
    for c in state.financials.checks:
        if c.id.startswith(prefix) and c.status == "fail" and c.period:
            out.setdefault(c.id[len(prefix):].rsplit(":", 1)[0] if prefix != "bal:" else "", {})[c.period] = c
    return out


def _gaps(checks: dict[str, CheckResult]) -> list[Gap]:
    return [Gap(p, c.expected, c.actual, c.diff, client_ref(c)) for p, c in sorted(checks.items())]


def _inner(sid: str) -> list[tuple[int, str]]:
    ids = fsa.by_id()
    return [(sign, ref) for sign, ref in (ids[sid].formula or ()) if ids[ref].is_subtotal]


def _carried(sid: str, period: str, subs: dict) -> float:
    """How much of this total's gap comes from failing totals inside it."""
    return sum(sign * ((subs[ref][period].diff or 0.0) if period in subs.get(ref, {}) else _carried(ref, period, subs))
               for sign, ref in _inner(sid))


def _failing_inside(sid: str, subs: dict) -> list[str]:
    out = []
    for _, ref in _inner(sid):
        out += [ref] if ref in subs else _failing_inside(ref, subs)
    return out


def _roots(subs: dict) -> dict[str, list[str]]:
    """Failing totals with a gap of their own -> the totals that only carry it further down."""
    def follows(sid):
        return bool(_failing_inside(sid, subs)) and all(
            abs((c.diff or 0.0) - _carried(sid, p, subs)) <= max(0.1, 0.02 * abs(c.diff or 0.0)) for p, c in subs[sid].items())
    order = [li.id for li in fsa.catalog() if li.id in subs]
    out = {sid: [] for sid in order if not follows(sid)}
    for sid in order:
        if sid in out:
            continue
        seen, todo = set(), [sid]
        while todo:
            for ref in _failing_inside(todo.pop(), subs):
                if ref in out and ref not in seen:
                    out[ref].append(sid)
                elif ref not in out:
                    todo.append(ref)
                seen.add(ref)
    return out


def build(state: DealState) -> list[Issue]:
    """Every problem behind a failed check, the ones that block the final workbook first."""
    fin = state.financials
    ids = fsa.by_id()
    unit = units.LABELS.get(fin.unit or "", fin.unit or "")
    subs, bal = _fails(state, "sub:"), _fails(state, "bal:").get("", {})
    srcs = _fails(state, "src:")
    total_of = {m.id: m.fsa_id for m in state.mapping_log if m.id in srcs and m.fsa_id in subs}
    roots = _roots(subs)
    out: list[Issue] = []
    tries = _Tries(state) if (bal or subs) else None

    def part(sid: str) -> Part:
        p = Part(sid, ids[sid].label, _gaps(subs[sid]), [ids[x].label for x in dict.fromkeys(roots[sid])])
        p.file_gap = any(_same_gap(state, srcs[k], subs[sid]) for k, s in total_of.items() if s == sid)
        return p

    def ids_of(sids) -> set[str]:
        return {c.id for s in sids for c in subs[s].values()}

    folded: set[str] = set()
    if bal:
        mine = [s for s in roots if ids[s].statement == "bs" and set(subs[s]) & set(bal)]
        below = [x for s in mine for x in roots[s]]
        folded = set(mine) | set(below)
        i = Issue(f"bal", BALANCE, "The balance sheet does not balance", _gaps(bal), unit, "total_assets", blocking=True,
                  parts=[part(s) for s in mine], check_ids={c.id for c in bal.values()} | ids_of(folded),
                  question_ids={QUESTION + "balance"} | {f"{QUESTION}sub:{s}" for s in folded})
        must = {c.id for c in bal.values()} | ids_of(mine)
        i.fix = tries.find(must, {p: c.diff or 0.0 for p, c in bal.items()}, "total_assets", "the balance sheet")
        if i.fix is None:
            for p in i.parts:
                _advise(state, tries, p, subs)
        out.append(i)
    for sid, below in roots.items():
        if sid in folded:
            continue
        p = part(sid)
        _advise(state, tries, p, subs)
        same = next((i for i in out if p.fix and i.kind == "total" and i.parts[0].fix and i.parts[0].fix.sig == p.fix.sig), None)
        if same is not None:                  # one line in the wrong group: two totals off, one fix
            same.parts[0].carried += [p.label, *p.carried]
            same.check_ids |= ids_of([sid, *below])
            same.question_ids |= {f"{QUESTION}sub:{s}" for s in [sid, *below]}
            continue
        out.append(Issue(f"sub:{sid}", "total", f"{ids[sid].label} does not match the client's figure", p.gaps, unit, sid,
                         parts=[p], check_ids=ids_of([sid, *below]),
                         question_ids={f"{QUESTION}sub:{s}" for s in [sid, *below]},
                         default_reason=_client_note(state, ids[sid].label)))
    for key, cs in srcs.items():
        qid = QUESTION + "src:" + key
        sid = total_of.get(key)
        home = next((i for i in out if sid and any(c.id in i.check_ids for c in subs[sid].values())), None)
        if home is not None:
            home.check_ids |= {c.id for c in cs.values()}
            home.question_ids.add(qid)
            continue
        first = next(iter(cs.values()))
        lab = re.search(r"'([^']+)'", first.message)
        parts = key.split("|")
        where = parts[0] + (f", page {parts[1][1:]}" if len(parts) > 1 and re.fullmatch(r"p\d+", parts[1])
                            else (f" › {parts[1]}" if len(parts) > 1 else ""))
        out.append(Issue(f"src:{key}", "client_total", f"“{lab.group(1) if lab else 'A total'}” in the client's file does not add up",
                         _gaps(cs), "the file's unit", where=where, check_ids={c.id for c in cs.values()}, question_ids={qid},
                         default_reason=""))
    for c in fin.checks:
        if c.id.startswith("per:") and c.status != "pass":
            out.append(Issue(c.id, "years", "Years are missing between the actuals" if c.id == "per:gap" else
                             "The projections do not start right after the last actual year",
                             [Gap(c.message, None, None, 0.0)], message=c.message, check_ids={c.id}))
    for i in out:
        a = next((a for a in state.accepted_checks if a.key == i.key), None)
        if a is not None:
            same = set(a.gaps) == set(i.signature) and all(abs(a.gaps[p] - d) <= 0.01 for p, d in i.signature.items())
            i.accepted, i.lapsed = (a, None) if same else (None, a)
    return out


def _same_gap(state: DealState, src: dict[str, CheckResult], sub: dict[str, CheckResult]) -> bool:
    """The client's lines miss its own total by what we miss it by: the mapping is not the cause."""
    where = next(iter(src.values())).id[len("src:"):].split("|")
    table = next((t for t in state.financials.tables
                  if t.get("where") in (" › ".join(where[:2]), f"{where[0]} p.{where[1][1:]}" if len(where) > 1 else "")), {})
    both = set(src) & set(sub)
    try:
        return bool(both) and all(abs(units.convert(src[p].diff or 0.0, table.get("unit") or state.financials.unit, state.financials.unit)
                                      + (sub[p].diff or 0.0)) <= max(0.1, 0.02 * abs(sub[p].diff or 0.0)) for p in both)
    except (ValueError, TypeError, KeyError):
        return False


def _client_note(state: DealState, label: str) -> str:
    """The client's own footnote explaining this gap, when the agent found one."""
    r = next((r for r in state.financials.master_rows
              if r.get("heading") == "Explained by the client's note" and r["label"].startswith(label + ":")), None)
    m = re.search(r'its note says: "(.+?)"', r.get("review") or "") if r else None
    return f"The client's note explains it: {m.group(1)}" if m else ""


def _advise(state: DealState, tries: "_Tries", p: Part, subs: dict) -> None:
    p.fix = tries.find({c.id for c in subs[p.fid].values()}, {g.period: g.diff or 0.0 for g in p.gaps}, p.fid, p.label)
    if p.fix:
        return
    fin, years = state.financials, {g.period for g in p.gaps}
    feeds = _weights(p.fid)
    for li in fsa.items(fsa.by_id()[p.fid].statement, inputs_only=True):
        per = {q for g in (fin.historicals, fin.projections) for q, v in g.get(li.id, {}).items() if v.value}
        if li.id in feeds and per and not per & years:
            p.missing.append((fin.segment_labels or {}).get(li.id) or li.label)
    p.missing = list(dict.fromkeys(p.missing))
    stmt = fsa.by_id()[p.fid].statement
    seen = [r["label"] for r in fin.master_rows if r.get("role") == "unused" and r.get("statement") == stmt
            and any((r.get("values") or {}).get(q) for q in years)]
    p.unused = list(dict.fromkeys(seen))[:3]
    if stmt == "pnl":
        p.zero = [r["label"] for r in fin.master_rows if r.get("role") == "input" and r.get("fsa_id") in feeds
                  and all((r.get("values") or {}).get(q) == 0 for q in years)]


# ----------------------------------------------------------------------------- fixes, tried before they are offered
def _weights(sid: str) -> dict[str, int]:
    """Input line -> +1 / -1 (how it enters this total)."""
    out: dict[str, int] = {}
    for sign, ref in fsa.by_id()[sid].formula or ():
        if fsa.by_id()[ref].is_subtotal:
            for k, s in _weights(ref).items():
                out[k] = out.get(k, 0) + sign * s
        else:
            out[ref] = out.get(ref, 0) + sign
    return out


def _equal(a: float, b: float) -> bool:
    """The same amount, allowing for rounding. Much tighter than the check tolerance: it is evidence."""
    return abs(abs(a) - abs(b)) <= max(0.11, 0.002 * abs(b))


class _Tries:
    """The figures as they stand, to try a change on and see which checks it settles or breaks."""

    def __init__(self, state: DealState):
        self.state = state
        self.periods = state.financials.periods_actual + state.financials.periods_estimate
        self.flat = edits.figures(state)
        self.totals = edits.client_totals(state)
        self.before = self._failing({})
        self.mids = {id(r): [m.id for m in ms] for r, ms in zip(state.financials.master_rows, lines.decisions(state)[0])}

    def _failing(self, change: dict[tuple[str, str], float]) -> set[str]:
        flat = {k: dict(v) for k, v in self.flat.items()}
        for (fid, p), delta in change.items():
            flat.setdefault(fid, {})[p] = flat.get(fid, {}).get(p, 0.0) + delta
        return {c.id for c in reconcile.subtotal_checks(flat, self.totals, self.periods) if c.status == "fail"}

    def settles(self, must: set[str], change: dict[tuple[str, str], float]) -> bool:
        after = self._failing(change)
        return not (after & must) and after <= self.before

    def find(self, must: set[str], gap: dict[str, float], fid: str, what: str) -> Fix | None:
        st, stmt = self.state, fsa.by_id()[fid].statement
        gap = {p: d for p, d in gap.items() if d}
        if not gap:
            return None
        years = sorted(gap)
        span = "in every year it fails" if len(years) > 1 else f"in {years[0]}"
        for e in st.figure_edits:
            delta = e.value - (e.original or 0.0)
            if e.applied and {e.period} == set(gap) and self.settles(must, {(e.fsa_id, e.period): -delta}):
                name = e.line_label or fsa.by_id()[e.fsa_id].label
                return Fix("undo", f"The gap is your change to {name}, {e.period}. Undoing it closes the gap.", "Undo my change",
                           row=name, edit_id=e.id)
        rows = [r for r in st.financials.master_rows if r.get("statement") == stmt and not r.get("adjustment")]
        used = [r for r in rows if r.get("role") == "input" and r.get("fsa_id")]
        val = lambda r, p: (r.get("values") or {}).get(p) or 0.0
        for r in used:
            if all(_equal(2 * val(r, p), gap[p]) for p in years) and \
                    self.settles(must, {(r["fsa_id"], p): -2 * val(r, p) for p in years}):
                return Fix("flip", f"“{r['label']}” looks entered with the wrong sign. Reversing it closes the gap {span}.",
                           "Reverse the sign", row=r["label"], figures=[(r["fsa_id"], p, -val(r, p)) for p in years])
        inputs = [li.id for li in fsa.items(stmt, inputs_only=True) if not li.writes_to and not li.memo]
        for r in (r for r in rows if r.get("role") == "unused"):
            if not all(_equal(val(r, p), gap[p]) for p in years):
                continue
            fits = [f for f in inputs if self.settles(must, {(f, p): v for p, v in r["values"].items() if v})]
            mids = self._decisions(r)
            if fits and mids:
                return Fix("map", f"“{r['label']}” is not used, and its amount equals the gap {span}. "
                                  f"Adding it to {what} closes the gap.", "Add the line", row=r["label"], mids=mids, fits=fits)
        hits = [r for r in used if all(_equal(val(r, p), gap[p]) for p in years) and self._decisions(r)]
        for r in reversed(hits):
            out = {(r["fsa_id"], p): -v for p, v in r["values"].items() if v}
            if self.settles(must, out):
                twin = next((x for x in hits if x is not r), None)
                why = (f"“{r['label']}” and “{twin['label']}” carry the same amounts, so one looks counted twice." if twin else
                       f"“{r['label']}” equals the gap {span}, so it looks counted twice.")
                return Fix("drop", f"{why} Leaving it out closes the gap.", "Leave the line out", row=r["label"],
                           mids=self._decisions(r))
        for r in hits:
            out = {(r["fsa_id"], p): -v for p, v in r["values"].items() if v}
            fits = []
            for f in inputs:
                if f != r["fsa_id"]:
                    move = dict(out)
                    for p, v in r["values"].items():
                        if v:
                            move[(f, p)] = move.get((f, p), 0.0) + v
                    if self.settles(must, move):
                        fits.append(f)
            if fits:
                return Fix("move", f"“{r['label']}” looks placed in the wrong group: its amount equals the gap {span}. "
                                   "Moving it closes the gap.", "Move the line", row=r["label"], mids=self._decisions(r), fits=fits)
        return None

    def _decisions(self, row: dict) -> list[str]:
        """The mapping decisions to change to move a Master Data row."""
        return self.mids.get(id(row), [])


# ----------------------------------------------------------------------------- the analyst's decisions
def find(state: DealState, key: str) -> Issue:
    i = next((i for i in build(state) if i.key == key), None)
    if i is None:
        raise KeyError(key)
    return i


def accept(state: DealState, key: str, reason: str, by: str = "user:analyst") -> Issue:
    if not reason.strip():
        raise ValueError("Say why the gap is acceptable. The reason is kept in the workbook.")
    i = find(state, key)
    state.accepted_checks = [a for a in state.accepted_checks if a.key != key] + [
        CheckAcceptance(key=key, title=i.title, reason=reason.strip(), gaps=i.signature, by=by)]
    sync(state)
    return i


def reopen(state: DealState, key: str) -> CheckAcceptance:
    a = next((a for a in state.accepted_checks if a.key == key), None)
    if a is None:
        raise KeyError(key)
    state.accepted_checks = [x for x in state.accepted_checks if x.key != key]
    sync(state)
    return a


def sync(state: DealState) -> None:
    """Keep the agent's questions in step with the acceptances: accepting a gap answers its question, and
    taking it back (or a gap that has changed) opens the question again."""
    if not (state.accepted_checks or any((q.answer or "").startswith(ACCEPTED) for q in state.questions)):
        return
    reasons = {qid: i.accepted for i in build(state) for qid in i.question_ids if i.accepted}
    failing = {qid for i in build(state) if not i.accepted for qid in i.question_ids}
    for q in state.questions:
        if not q.id.startswith(QUESTION):
            continue
        if q.id in reasons:
            q.answer, q.answered_by = ACCEPTED + reasons[q.id].reason, reasons[q.id].by
        elif (q.answer or "").startswith(ACCEPTED) and q.id in failing:
            q.answer = q.answered_by = None
    edits.refresh_status(state)


def balance_note(state: DealState, found: list[Issue] | None = None) -> tuple[str, bool] | None:
    """What the workbook says about a balance sheet that does not balance: (text, accepted)."""
    i = next((i for i in (build(state) if found is None else found) if i.kind == BALANCE), None)
    if i is None:
        return None
    gaps = ", ".join(f"{g.period} {reconcile.fmt(g.diff)}" for g in i.gaps)
    if i.accepted:
        return f"The balance sheet does not balance ({gaps}). Accepted by the analyst: {i.accepted.reason}", True
    return f"DRAFT: the balance sheet does not balance ({gaps}). Fix it, or accept the gap with a reason, before using this workbook.", False
