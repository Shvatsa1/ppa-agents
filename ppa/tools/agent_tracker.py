"""Generate the Agent Tracker workbook from the live agent registry and specs.

    python -m ppa.tools.agent_tracker [--out "GT Valuations Agent Tracker.xlsx"]

Sheets
  Overview          one row per agent (the original tracker columns + stage and status)
  External Inputs   everything that enters from outside the system (client files, deal documents, market
                    data, analyst answers, deal set-up) and which agents receive it
  IO Mapping        end-to-end view: workflow order, every input/output with source and destination,
                    agent-to-agent handoffs, dependency matrix, shared fields, tab ownership, gaps/overlaps
  01 Data Entry ... one subsheet per agent: responsibilities, inputs, outputs, data dependencies,
                    inter-agent communication, validation & error handling

Everything about dependencies is derived from each agent's reads/writes (the same code the orchestrator
uses), so the workbook always matches the implemented workflow. Contains no client data.
"""
from __future__ import annotations

import argparse
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from ppa.agents.base import Agent
from ppa.agents.registry import all_agents
from ppa.agents.specs import KNOWN_GAPS, SHARED_FIELDS, AgentSpec
from ppa.orchestrator.graph import build_graph, edges, paths_overlap, stages, topo_order

ROLE_LABEL = {"client_data": "Client data", "spa": "SPA", "deal_doc": "Deal document",
              "market_data": "Market data", "template": "GT template"}
EXTERNAL_PATHS = ("files", "deal")          # written by uploads / the deal form, not by agents

HEAD_FILL = PatternFill("solid", fgColor="4B2E83")
SECTION_FILL = PatternFill("solid", fgColor="E8E1F5")
BUILT_FILL = PatternFill("solid", fgColor="E2F0D9")
PLANNED_FILL = PatternFill("solid", fgColor="FFF2CC")
WARN_FILL = PatternFill("solid", fgColor="FCE4D6")
THIN = Side(style="thin", color="BFBFBF")
BOX = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
WRAP = Alignment(wrap_text=True, vertical="top")


# ------------------------------------------------------------------------------------------ model
class System:
    def __init__(self, agents: list[Agent]):
        self.agents = agents
        self.by = {a.name: a for a in agents}
        self.order = topo_order(agents)
        self.stage = stages(agents)
        self.deps = build_graph(agents)
        self.edges = edges(agents)

    def spec(self, name: str) -> AgentSpec:
        return self.by[name].spec

    def title(self, name: str) -> str:
        return self.by[name].title if name in self.by else name

    def label(self, name: str) -> str:
        return f"{self.spec(name).title} (S{self.stage[name]})"

    def status(self, name: str) -> str:
        a = self.by[name]
        return "Built" if a.built else f"Planned - phase {a.phase}"

    def consumers(self, path: str, exclude: str | None = None) -> list[str]:
        return [n for n in self.order if n != exclude
                and any(paths_overlap(r, path) for r in self.by[n].reads)]

    def producers(self, path: str) -> list[str]:
        return [n for n in self.order if any(paths_overlap(w, path) for w in self.by[n].writes)]

    def parallel(self, name: str) -> list[str]:
        return [n for n in self.order if n != name and self.stage[n] == self.stage[name]]

    def source_text(self, src: str) -> str:
        kind, _, what = src.partition(":")
        if kind == "agent":
            return f"{self.spec(what).title} agent (stage {self.stage[what]})"
        if kind == "upload":
            return f"Upload - {ROLE_LABEL.get(what, what)}"
        return {"analyst": "Analyst (answer / override)", "deal": "Deal set-up form"}.get(kind, src)

    def sheet_name(self, name: str) -> str:
        i = self.order.index(name) + 1
        return f"{i:02d} {self.spec(name).title}"[:31].replace("/", "-")

    def gaps(self) -> list[tuple[str, str, str]]:
        found = list(KNOWN_GAPS)
        for n in self.order:
            a = self.by[n]
            for r in a.reads:
                if r.split(".")[0] in EXTERNAL_PATHS:
                    continue
                if not self.producers(r):
                    found.append(("Gap (derived)", f"{a.title} reads {r} but no agent writes it",
                                  "Add a producer or make it an analyst input."))
            for w in a.writes:
                if not self.consumers(w, exclude=n) and n != "assembly":
                    found.append(("Terminal output (derived)", f"{a.title} writes {w}; no agent reads it",
                                  "Lands only in the workbook / UI. Confirm that is intended."))
        for i, x in enumerate(self.order):
            for y in self.order[i + 1:]:
                both = [(w1, w2) for w1 in self.by[x].writes for w2 in self.by[y].writes if paths_overlap(w1, w2)]
                for w1, w2 in both:
                    found.append(("Overlap (derived)", f"{self.title(x)} writes {w1} and {self.title(y)} writes {w2}",
                                  "Two writers of one field: the runner would reject this; resolve ownership."))
        return found


# ------------------------------------------------------------------------------------------ writer
class Sheet:
    def __init__(self, ws, widths: list[int]):
        self.ws, self.row = ws, 1
        for i, w in enumerate(widths, 1):
            ws.column_dimensions[get_column_letter(i)].width = w
        self.ncols = len(widths)

    def title(self, text: str, sub: str = ""):
        c = self.ws.cell(self.row, 1, text)
        c.font = Font(bold=True, size=14, color="4B2E83")
        self.row += 1
        if sub:
            c = self.ws.cell(self.row, 1, sub)
            c.font = Font(italic=True, color="595959")
            self.row += 1
        self.row += 1

    def section(self, text: str, note: str = ""):
        for col in range(1, self.ncols + 1):
            self.ws.cell(self.row, col).fill = SECTION_FILL
        c = self.ws.cell(self.row, 1, text)
        c.font = Font(bold=True, size=12)
        if note:
            self.ws.cell(self.row, 2, note).font = Font(italic=True, color="595959")
        self.row += 1

    def header(self, cols: list[str]):
        for i, h in enumerate(cols, 1):
            c = self.ws.cell(self.row, i, h)
            c.font, c.fill, c.alignment, c.border = Font(bold=True, color="FFFFFF"), HEAD_FILL, WRAP, BOX
        self.row += 1

    def line(self, values: list, fill: PatternFill | None = None, bold_first: bool = False):
        for i, v in enumerate(values, 1):
            c = self.ws.cell(self.row, i, v)
            c.alignment, c.border = WRAP, BOX
            if fill is not None:
                c.fill = fill
            if bold_first and i == 1:
                c.font = Font(bold=True)
        self.row += 1

    def kv(self, key: str, value: str):
        self.ws.cell(self.row, 1, key).font = Font(bold=True)
        self.ws.cell(self.row, 1).alignment = WRAP
        c = self.ws.cell(self.row, 2, value)
        c.alignment = WRAP
        if self.ncols > 2:
            self.ws.merge_cells(start_row=self.row, start_column=2, end_row=self.row, end_column=self.ncols)
        self.row += 1

    def gap(self, n: int = 1):
        self.row += n


def _no_path(source: str) -> str:
    return "(uploaded file contents)" if source.startswith("upload:") else "(analyst answer / config)"


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {x}" for x in items)


# ------------------------------------------------------------------------------------------ sheets
def overview(wb: Workbook, s: System):
    ws = wb.active
    ws.title = "Overview"
    sh = Sheet(ws, [7, 22, 30, 50, 40, 30, 50, 60, 9, 18])
    sh.header(["SL No.", "Agent Name", "Runs in Parallel with ", "Context It gets (input)", "Tools it gets",
               "Model Needed", "Output Expected", "Description", "Stage", "Status"])
    for i, n in enumerate(s.order, 1):
        sp, a = s.spec(n), s.by[n]
        par = ", ".join(s.title(p) for p in s.parallel(n)) or "None"
        ups = sorted(s.deps[n], key=s.order.index)
        par_text = f"{par} (stage {s.stage[n]}" + (f"; waits for {', '.join(s.title(u) for u in ups)})"
                                                     if ups else "; no upstream agents)")
        inputs = _bullets([f"{x.what} - from {s.source_text(x.source)}" + (" [required]" if x.required else "")
                           for x in sp.inputs])
        outputs = _bullets([f"{o.what} -> {o.path}" + (f" (tab: {o.tab})" if o.tab else "") for o in sp.outputs])
        desc = sp.purpose + "\n\nSubsheet: " + s.sheet_name(n)
        sh.line([i, sp.title, par_text, inputs, _bullets(sp.tools), sp.model, outputs, desc, s.stage[n],
                 s.status(n)], fill=BUILT_FILL if a.built else None)
    ws.freeze_panes = "C2"
    sh.gap()
    sh.ws.cell(sh.row, 2, "Generated from ppa/agents/specs.py + the orchestrator graph "
                          "(python -m ppa.tools.agent_tracker). Edit the specs, not this sheet.").font = \
        Font(italic=True, color="595959")


def io_mapping(wb: Workbook, s: System):
    ws = wb.create_sheet("IO Mapping")
    sh = Sheet(ws, [16, 24, 34, 30, 36, 40, 34, 12, 10])
    sh.title("Agent Input-Output Mapping",
             "End-to-end view of the multi-agent workflow. Derived from each agent's reads/writes: the same "
             "graph the orchestrator runs.")

    # A. workflow order
    sh.section("A. Workflow order and data handoff sequence",
               "Agents in one stage do not depend on each other (parallel-safe). The runner executes in this "
               "order; a blocked agent does not stop other branches.")
    sh.header(["Stage", "Agents", "Waits for (upstream)", "Hands off to (downstream)", "What moves",
               "Status"])
    for st in sorted(set(s.stage.values())):
        names = [n for n in s.order if s.stage[n] == st]
        ups = sorted({u for n in names for u in s.deps[n]}, key=s.order.index)
        downs = sorted({c for (p, c, _) in s.edges if p in names}, key=s.order.index)
        moves = sorted({path for (p, c, paths) in s.edges if p in names for path in paths})
        sh.line([f"Stage {st}", ", ".join(s.title(n) for n in names),
                 ", ".join(s.title(u) for u in ups) or "Uploads and deal set-up only",
                 ", ".join(s.title(d) for d in downs) or "Workbook + UI (end of pipeline)",
                 ", ".join(moves) or "-", ", ".join(f"{s.title(n)}: {s.status(n)}" for n in names)],
                bold_first=True)
    sh.gap()

    # B. register of every input and output
    sh.section("B. Input / output register",
               "Every input with its source and every output with its destination (consumers derived).")
    sh.header(["Agent (stage)", "Direction", "Data item", "State path", "Format / structure",
               "Source (input) / Destination (output)", "GT workbook tab", "Required", "Status"])
    for n in s.order:
        sp = s.spec(n)
        for x in sp.inputs:
            sh.line([s.label(n), "Input", x.what, x.path or _no_path(x.source), x.fmt, s.source_text(x.source),
                     "", "Yes" if x.required else "No", s.status(n)])
        for o in sp.outputs:
            cons = s.consumers(o.path, exclude=n)
            dest = ", ".join(s.label(c) for c in cons) or "Workbook / UI only"
            sh.line([s.label(n), "Output", o.what, o.path, o.fmt, dest, o.tab or "-", "", s.status(n)])
    sh.gap()

    # C. handoffs
    sh.section("C. Agent-to-agent handoffs", "Producer writes the path; consumer reads it on its next run.")
    sh.header(["From agent", "From stage", "To agent", "To stage", "Shared state path(s)",
               "Consumer needs it to run?", "Re-run trigger"])
    for p, c, paths in sorted(s.edges, key=lambda e: (s.stage[e[0]], s.order.index(e[0]), s.order.index(e[1]))):
        req = any(paths_overlap(r, q) for r in s.by[c].required for q in paths)
        sh.line([s.title(p), s.stage[p], s.title(c), s.stage[c], ", ".join(paths),
                 "Yes - blocked without it" if req else "No - runs with a placeholder / question",
                 f"Change to {', '.join(paths)} re-runs {s.title(c)}"])
    sh.gap()

    # D. dependency matrix
    sh.section("D. Dependency matrix", "Row agent consumes data from column agent (R = required, o = optional).")
    sh.header(["Consumer \\ Producer"] + [s.title(n) for n in s.order])
    for c in s.order:
        row = [s.title(c)]
        for p in s.order:
            if p not in s.deps[c]:
                row.append("")
                continue
            paths = [w for w in s.by[p].writes if any(paths_overlap(r, w) for r in s.by[c].reads)]
            req = any(paths_overlap(r, w) for r in s.by[c].required for w in paths)
            row.append("R" if req else "o")
        sh.line(row, bold_first=True)
    for col in range(2, len(s.order) + 2):
        ws.column_dimensions[get_column_letter(col)].width = max(ws.column_dimensions[get_column_letter(col)].width, 12)
    sh.gap()

    # E. shared fields
    sh.section("E. Shared fields and common reference sheets")
    sh.header(["Field / reference", "Set by", "Used by", "Rule"])
    for row in SHARED_FIELDS:
        sh.line(list(row))
    sh.gap()

    # F. tab ownership
    sh.section("F. GT workbook tab ownership", "Which agent fills which tab of GT's master sheet.")
    sh.header(["GT tab", "Owner agent", "Stage", "Status"])
    for n in s.order:
        for tab in s.spec(n).tabs:
            sh.line([tab, s.title(n), s.stage[n], s.status(n)])
    sh.gap()

    # G. gaps
    sh.section("G. Gaps, overlaps and duplicate-processing risks",
               "Known items plus anything detected automatically from reads/writes.")
    sh.header(["Type", "Item", "Resolution / decision"])
    for kind, item, res in s.gaps():
        sh.line([kind, item, res], fill=WARN_FILL if "Gap" in kind else None)
    ws.freeze_panes = "A4"


EXTERNAL_SOURCES = [
    # source key, label, who provides it, how it enters
    ("upload:client_data", "Client financial and operating data", "Client (sent to GT, uploaded by the analyst)",
     "Upload, tagged 'Client data'"),
    ("upload:spa", "Share purchase agreement", "Client / deal counsel", "Upload, tagged 'SPA'"),
    ("upload:deal_doc", "Deal documents", "Client / deal team (funds flow, closing statement)",
     "Upload, tagged 'Deal document'"),
    ("upload:market_data", "Market data", "GT analyst (Capital IQ, Bloomberg, Rf / ERP / size premium / royalty "
     "databases)", "Upload, tagged 'Market data'"),
    ("deal", "Deal set-up", "GT analyst", "New-deal form (unit, currency, standard, valuation date)"),
    ("analyst", "Analyst judgement and answers", "GT analyst / manager",
     "Questions panel answers, overrides, config files"),
]


def external_inputs(wb: Workbook, s: System):
    ws = wb.create_sheet("External Inputs")
    sh = Sheet(ws, [26, 40, 30, 36, 30, 34, 10, 30])
    sh.title("External Inputs",
             "Everything that enters the system from outside (not produced by another agent), who provides it "
             "and which agents receive it.")
    rows = [(n, x) for n in s.order for x in s.spec(n).inputs if not x.source.startswith("agent:")]

    sh.section("A. Summary by source", "One row per external source.")
    sh.header(["Source", "Provided by", "How it enters", "Data items", "Agents that receive it",
               "Blocks an agent if missing?", "", ""])
    for key, label, who, how in EXTERNAL_SOURCES:
        mine = [(n, x) for n, x in rows if x.source == key]
        if not mine:
            continue
        items = list(dict.fromkeys(x.what for _, x in mine))
        agents = list(dict.fromkeys(n for n, _ in mine))
        blocks = list(dict.fromkeys(s.title(n) for n, x in mine if x.required))
        sh.line([label, who, how, _bullets(items), ", ".join(s.label(n) for n in agents),
                 ("Yes - " + ", ".join(blocks)) if blocks else "No", "", ""], bold_first=True)
    sh.gap()

    sh.section("B. Agent x source matrix", "R = required external input, o = optional.")
    srcs = [e for e in EXTERNAL_SOURCES if any(x.source == e[0] for _, x in rows)]
    sh.header(["Agent (stage)"] + [e[1] for e in srcs])
    for n in s.order:
        cells = []
        for key, *_ in srcs:
            xs = [x for m, x in rows if m == n and x.source == key]
            cells.append("" if not xs else ("R" if any(x.required for x in xs) else "o"))
        sh.line([s.label(n)] + cells, bold_first=True)
    sh.gap()

    sh.section("C. Detailed register", "Every external input of every agent.")
    sh.header(["Agent (stage)", "Data item", "Source", "Provided by", "Format / file type", "State path",
               "Required", "Notes"])
    who_by = {k: w for k, _, w, _ in EXTERNAL_SOURCES}
    for key, *_ in EXTERNAL_SOURCES:
        for n, x in rows:
            if x.source != key:
                continue
            sh.line([s.label(n), x.what, s.source_text(x.source), who_by.get(x.source, ""), x.fmt,
                     x.path or _no_path(x.source), "Yes" if x.required else "No", x.note],
                    fill=PLANNED_FILL if x.required else None)
    sh.gap()
    sh.kv("Rules", "External market data is never invented: if it is not uploaded, the agent raises a question and "
                   "leaves a placeholder (CLAUDE.md s.2.5). Analyst answers are stored as overridden values and are "
                   "never overwritten by a re-run.")
    ws.freeze_panes = "A4"


def agent_sheet(wb: Workbook, s: System, n: str):
    sp, a = s.spec(n), s.by[n]
    ws = wb.create_sheet(s.sheet_name(n))
    sh = Sheet(ws, [30, 34, 34, 34, 30, 14])
    sh.title(f"{sp.title} agent",
             f"Stage {s.stage[n]} - {s.status(n)} - code: ppa/agents/{n}/ - spec: ppa/agents/specs.py")

    # 1
    sh.section("1. Agent responsibilities")
    sh.kv("Purpose", sp.purpose)
    sh.kv("Responsibilities", _bullets(sp.responsibilities))
    sh.kv("Tasks (in order)", "\n".join(f"{i}. {t}" for i, t in enumerate(sp.tasks, 1)))
    sh.kv("Expected outcome", sp.outcome)
    sh.kv("Model", sp.model)
    sh.kv("Tools", _bullets(sp.tools))
    sh.kv("GT workbook tabs filled", ", ".join(sp.tabs))
    if sp.human_in_loop:
        sh.kv("Analyst decisions", _bullets(sp.human_in_loop))
    sh.kv("Declared reads / writes", f"reads: {', '.join(a.reads)}\nwrites: {', '.join(a.writes)}\n"
                                     f"required to run: {', '.join(a.required) or '-'}")
    sh.gap()

    # 2
    sh.section("2. Input requirements")
    sh.header(["Data item", "Source", "State path", "Format / file type", "Notes", "Required"])
    for x in sp.inputs:
        sh.line([x.what, s.source_text(x.source), x.path or _no_path(x.source), x.fmt, x.note,
                 "Yes" if x.required else "No"], fill=PLANNED_FILL if x.required else None)
    sh.gap()

    # 3
    sh.section("3. Output requirements")
    sh.header(["Output", "State path", "Structure / data type", "GT tab", "Consumed by", ""])
    for o in sp.outputs:
        cons = s.consumers(o.path, exclude=n)
        sh.line([o.what, o.path, o.fmt, o.tab or "-", ", ".join(s.label(c) for c in cons) or "Workbook / UI", ""])
    sh.kv("Every value carries", "SourceRef (file, sheet/cell or page/clause, quote), confidence, status "
                                 "(filled / suggested / pending / needs_answer / overridden), set_by, reasoning.")
    sh.gap()

    # 4
    sh.section("4. Data dependencies", "Information this agent retrieves from other agents' outputs.")
    sh.header(["Upstream agent", "Stage", "State path read", "Used for", "Required?", ""])
    ups = sorted(s.deps[n], key=s.order.index)
    if not ups:
        sh.line(["None - reads only uploads and deal set-up", "", "", "", "", ""])
    for u in ups:
        paths = [w for w in s.by[u].writes if any(paths_overlap(r, w) for r in a.reads)]
        used = "; ".join(x.what for x in sp.inputs if x.source == f"agent:{u}") or "-"
        req = any(paths_overlap(r, w) for r in a.required for w in paths)
        sh.line([s.title(u), s.stage[u], ", ".join(paths), used, "Yes" if req else "No", ""])
    sh.gap()

    # 5
    sh.section("5. Inter-agent communication",
               "Agents never call each other: they exchange data through the shared deal state, in stage order.")
    sh.header(["Direction", "Counterparty", "Their stage", "Via state path", "When", ""])
    for u in ups:
        paths = [w for w in s.by[u].writes if any(paths_overlap(r, w) for r in a.reads)]
        sh.line(["Receives from", s.title(u), s.stage[u], ", ".join(paths),
                 f"After {s.title(u)} finishes (stage {s.stage[u]})", ""])
    downs = [c for (p, c, _) in s.edges if p == n]
    for c in sorted(set(downs), key=s.order.index):
        paths = next(ps for (p, cc, ps) in s.edges if p == n and cc == c)
        sh.line(["Sends to", s.title(c), s.stage[c], ", ".join(paths),
                 f"Read by {s.title(c)} at stage {s.stage[c]}; a change here re-runs it", ""])
    par = s.parallel(n)
    sh.line(["Runs in parallel with", ", ".join(s.title(p) for p in par) or "None", s.stage[n], "-",
             "Independent: no shared paths", ""])
    sh.line(["Questions", "Analyst (UI Questions panel)", "-", "questions",
             "Answer -> value set to overridden -> downstream re-run", ""])
    sh.gap()

    # 6
    sh.section("6. Validation and error handling")
    sh.header(["Check", "When it fails", "Blocking?", "", "", ""])
    for c in sp.checks:
        sh.line([c.check, c.on_fail, "Yes" if c.blocking else "No", "", "", ""],
                fill=WARN_FILL if c.blocking else None)
    sh.kv("Missing required input", f"Agent is marked blocked ({', '.join(a.required) or 'none'}); other branches "
                                    "continue; workbook keeps placeholders.")
    sh.kv("Judgement without reasoning/sources", "Downgraded to status=suggested (CLAUDE.md s.7).")
    sh.kv("Analyst overrides", "status=overridden values are never overwritten by a re-run.")
    sh.kv("Model failures", "Validated with pydantic, retried up to 2 times; policy denials are shown, never retried.")
    if sp.open_points:
        sh.gap()
        sh.section("Open points")
        for p in sp.open_points:
            sh.kv("-", p)
    ws.freeze_panes = "A3"


def build(out: Path) -> Path:
    s = System(all_agents())
    wb = Workbook()
    overview(wb, s)
    external_inputs(wb, s)
    io_mapping(wb, s)
    for n in s.order:
        agent_sheet(wb, s, n)
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default="GT Valuations Agent Tracker.xlsx")
    args = ap.parse_args(argv)
    print(f"wrote {build(Path(args.out))}")


if __name__ == "__main__":
    main()
