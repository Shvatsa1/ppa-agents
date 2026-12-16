# PPA Automation for GT Valuations — Master Build Prompt

You are the lead engineer building a multi-agent system that automates Purchase Price Allocation (PPA) models for GT's Valuations team. Read this whole file before writing code. Build one milestone at a time (section 14). After each one, stop, run the acceptance checks, and report what works, what doesn't, and any assumptions you made.

---

## 1. What we are building

When one company acquires another, accounting rules (ASC 805 / IFRS 3 / Ind AS 103) require the buyer to split the purchase price into:

1. **Tangible net assets at fair value**: the target's balance sheet, restated to fair value.
2. **Identifiable intangibles**: customer relationships, order backlog, trade name, technology, non-compete. These are valued with MPEEM (multi-period excess earnings) and relief-from-royalty.
3. **Goodwill**: the residual, i.e. consideration − FV tangible net assets − intangibles + deferred tax liability on intangibles.

GT analysts do this today in a large master Excel workbook. Our system:

- Takes client files in **any format**: Excel workbooks with differing layouts, units and line-item names; PDFs (audited accounts, SPA); Word docs.
- Runs a pipeline of specialised agents. Each agent reads documents, makes judgement calls with cited sources, and fills its part of a shared deal state.
- Writes inputs into **GT's own Excel template**, so GT's formulas compute every number. Cells still waiting for data get a visible placeholder and a question.
- Shows the analyst a web UI with uploads, mappings, open questions, agent status and the workbook download.

Users are GT valuation analysts and managers. Reviewers must be able to trace every number to a formula or to a cited source.

---

## 2. Hard constraints (never violate)

1. **No client data in this repo, ever.** Real files live only in `data/` (gitignored) on the GT laptop. Commit only synthetic fixtures under `fixtures/synthetic/`, publicly filed SPAs under `fixtures/public_spa/` (SEC/exchange filings, for testing the SPA reader), the Agent Tracker under `docs/tracker/`, and GT's blank FSA template under `templates/` (committed with GT's approval after `python -m ppa.tools.sanitize_template` strips hidden external links, stale names and author metadata). The pre-commit hook fails if a `.xlsx/.xls/.xlsm/.csv/.pdf/.docx` file is staged outside those folders, and scans every staged file against `local/denylist.txt`. Do not paste real client names, numbers or line items into code, tests, prompts or comments.
2. **Two environments.** The system is built on a dev machine (Linux/macOS) and runs on a **GT Windows laptop** that may have a proxy, no admin rights, no Docker and no Node. Therefore:
   - Use pure Python 3.11+ with pinned versions in `requirements.txt`. Use no packages that need a compiler on Windows.
   - **No Node build step on the GT laptop.** The case screens are React, built on the dev machine (`ui/`, `node build.mjs`); the built files in `app/static/ui/` are committed and served by FastAPI. Rebuild and commit them with every change under `ui/`. The older workspace and evidence panels are Jinja2 + HTMX. No CDN.
   - Keep all paths OS-agnostic (`pathlib`). Provide `run.bat` and `run.sh`.
   - **PowerShell script execution is disabled on the GT laptop.** Never ship `.ps1` scripts or rely on `Activate.ps1`. Use `.bat` files (Command Prompt), and call the venv's interpreter directly (`.venv\Scripts\python.exe -m ...`) instead of activating it.
3. **The LLM never does valuation arithmetic.** Agents extract, classify, map, choose and justify. Numbers are computed by GT's Excel formulas or by deterministic, unit-tested Python. If an agent's output contains a computed figure, the code must recompute it, not trust it.
4. **Every value carries provenance**: source file, sheet and cell (or PDF page and clause), plus confidence and which agent or user set it.
5. **Never invent external data** (risk-free rate, ERP, betas, royalty rates, attrition). Read it from an uploaded export or ask the analyst. A missing input becomes a question and a placeholder, never a guess presented as fact. Agents may *suggest* a value marked `status=suggested`, with reasoning, for the analyst to confirm.
6. **GT's template is the authority.** Never restructure, rename or delete anything in a GT template. Write only to cells declared as inputs in `template_map.yaml`, and assert that a target cell is not a formula before writing.
7. **LLM provider-agnostic.** All model calls go through `ppa/llm/provider.py`, configured by `.env`. It must support these providers, plus HTTPS proxy settings and a custom CA bundle:
   - `anthropic` (API key, or Bedrock/Vertex if that is how the machine is authenticated)
   - `azure_openai` and any OpenAI-compatible endpoint
   - **`claude_code`**: shells out to the locally installed Claude Code in headless mode (`claude -p --output-format json`). It passes the full prompt, including the JSON schema, on **stdin, never as a command-line argument**, which avoids Windows quoting problems and length limits. It parses the JSON result, enforces a timeout and logs each call. **This is the default on the GT laptop**, where Claude Code is the model access that is known to work.
     - On Windows, resolve the executable with `shutil.which("claude")`, preferring `claude.cmd` or `claude.exe`. Never invoke `claude.ps1` or go through PowerShell, because script execution is disabled there.
     - Allow an explicit override with `CLAUDE_CODE_PATH` in `.env`.
     - **Keep each call lean and isolated.** A bare test call on the GT laptop loaded about 27k tokens of context (Claude Code's own setup plus unrelated memory/CLAUDE.md notes from the user's home folder) and cost about $0.085.
       - Run every call with its working directory set to a clean per-run folder (`data/runs/<deal>/<ts>/llm/`), never the user's home or the repo root.
       - Use these print-mode flags (verified against the CLI reference):
         - `--system-prompt-file <agent prompt.md>` replaces the default system prompt
         - `--tools ""` disables tools
         - `--max-turns 1`
         - `--model <alias>`: `sonnet` for mapping/classification, `opus` for judgement
         - `--no-session-persistence`
         - `--max-budget-usd <cap>`
         - `--json-schema '<schema>'` for validated structured output, only when invoking a real `claude.exe`; with `claude.cmd`, put the schema in the prompt and validate with pydantic
         - Parse `structured_output` if present, else `result`.
       - **Never use `--bare`, `--dangerously-skip-permissions` or `--setting-sources` to skip settings on the GT laptop.** GT enforces its AI security policy through Claude Code settings and hooks, and the system must stay inside it. A policy denial is recorded and shown to the user, never retried with reworded content.
       - Verified output shape (GT laptop, 7 Dec): a single JSON object with `result` (the text), `is_error`, `total_cost_usd`, `usage` (input, output and cache tokens), `modelUsage`, `duration_ms` and `session_id`. Parse `result` as the agent's JSON. Log the cost and usage fields.

   Use structured output (JSON schema / tool calling), validate with pydantic, retry up to 2 times on validation failure, and log tokens and cost per call where the provider reports them.
8. **One-way code flow.** The GT laptop can clone and pull from GitHub but cannot push. Therefore:
   - Everything machine- or engagement-specific lives in a gitignored `local/` overlay: `local/.env`, `local/template_map.yaml`, `local/fsa_line_items.yaml`, `local/synonyms.yaml`. The config loader reads `config/` first, then lets `local/` override it, so `git pull` never conflicts with laptop edits.
   - Code fixes made on the GT laptop are not committed there. They are exported with `git diff > data/patches/<yyyymmdd>-<topic>.patch` and re-applied on the dev machine (by hand or by Claude Code from a description).
   - Design for this: the dev machine must ship code complete enough that the laptop only needs config, not code changes.
9. **Configurable accounting standard** (`ASC805` | `IFRS3` | `INDAS103`) and currency/unit per deal.

---

## 3. Tech stack

- Python 3.11+, FastAPI, Uvicorn, Jinja2, HTMX (vendored), pydantic v2
- openpyxl (read/write xlsx), pandas (tabular wrangling), xlrd (legacy .xls)
- Recalculation backends, chosen by `RECALC_BACKEND` in `.env`:
  - `xlwings`: drives installed desktop Excel (GT Windows laptop)
  - `libreoffice`: headless `soffice --convert-to xlsx` round-trip (dev machine)
  - `none`: skip recalculation (unit tests)
- pdfplumber or pypdf for PDF text; optional OCR fallback behind a flag (do not make it a hard dependency)
- python-docx for Word
- rapidfuzz for synonym/fuzzy line-item matching
- pytest for tests
- Storage: the filesystem under `data/` (JSON state per run). No database for v1.

---

## 4. Repository layout

```
ppa-agents/
  CLAUDE.md                  this file
  README.md                  setup for dev machine AND GT laptop (proxy, venv, .env, run)
  requirements.txt
  .env.example               LLM_PROVIDER (anthropic|azure_openai|openai_compat|claude_code), LLM_MODEL, keys, HTTPS_PROXY, CA_BUNDLE, RECALC_BACKEND
  local/                     GITIGNORED overlay: .env, template_map.yaml, fsa_line_items.yaml, synonyms.yaml (GT laptop)
  run.bat / run.sh
  app/
    main.py                  FastAPI app
    routes/                  deals, uploads, mappings, questions, runs, downloads
    templates/               Jinja2 + HTMX pages
    static/                  htmx.min.js (vendored), css
  ppa/
    state/
      models.py              deal-state pydantic models (section 5)
      store.py               load/save/version state under data/runs/<deal_id>/
    orchestrator/
      graph.py               agent dependency graph (section 6)
      runner.py              run all / run one / rerun downstream; blocking-question handling
    agents/
      base.py                Agent contract (section 7)
      data_entry/            agent.py, prompt.md, tools.py, schema.py
      spa_reader/
      identification/
      fair_value/
      comparables/
      wacc/
      dcf/
      mpeem/
      rfr/
      consideration_fv/      earn-out fair value + PV of deferred consideration (11th agent)
      assembly/
      specs.py               responsibilities, inputs, outputs, checks per agent (source of the Agent Tracker)
    intake/
      profiler.py            sheet inventory, header rows, periods, units, orientation
      classifier.py          sheet type classification
      mapper.py              line item → GT FSA line item (dictionary → fuzzy → LLM)
      normaliser.py          units, currency, period labels, sign conventions
      reconcile.py           accounting identity checks
      pdf_text.py / docx_text.py
    excel/
      template_map.yaml      deal-state field → template cell/named range (filled per GT template)
      writer.py              write inputs only; placeholder style + comment for pending
      recalc.py              xlwings | libreoffice | none
      reader.py              read computed results for checks
    llm/
      provider.py            provider adapter, structured output, retries, token logging
    tools/
      structure_dump.py      template/workbook structure extractor (section 11)
      make_synthetic.py      synthetic fixture generator (section 12)
  config/
    fsa_line_items.yaml      GT FSA P&L and BS canonical line items (placeholder until GT template is mapped)
    synonyms.yaml            generic synonyms → canonical line item
    checks.yaml              reconciliation tolerances
  fixtures/synthetic/        acme_minimal/, acme_full/, acme_solved/ (generated, committed)
  data/                      GITIGNORED: clients/, runs/, uploads/, per-client mappings
  docs/
    assumptions.md           every convention you assumed and why
    agent_specs.md           generated summary of each agent's I/O
  tests/
```

---

## 5. Deal state (the contract between agents)

Agents do not call each other. Each agent reads the sections it depends on and writes only its own section of one `DealState` document. Define these in `ppa/state/models.py`:

```python
class SourceRef(BaseModel):
    file: str
    sheet: str | None = None
    cell: str | None = None          # e.g. "C14" or "C14:H14"
    page: int | None = None
    clause: str | None = None        # e.g. "3.2(b)"
    quote: str | None = None         # short verbatim snippet, <= 200 chars

class Val(BaseModel, Generic[T]):
    value: T | None = None
    unit: str | None = None          # "INR_lakh", "INR_crore", "USD_mn", "%", "x"
    currency: str | None = None
    period: str | None = None        # "FY24A", "FY26E", "2025-03-31"
    sources: list[SourceRef] = []
    confidence: Literal["high","medium","low"] = "medium"
    status: Literal["filled","suggested","pending","needs_answer","overridden"] = "pending"
    set_by: str                      # agent name or "user:<id>"
    reasoning: str | None = None     # for judgement calls

class Question(BaseModel):
    id: str
    agent: str
    field_path: str                  # dotted path into DealState
    text: str
    blocking: bool
    options: list[str] | None = None
    answer: str | None = None
    answered_by: str | None = None

class DealState(BaseModel):
    deal: DealMeta                   # id, name, target, acquirer, standard, currency, base_unit, valuation_date
    files: list[FileRecord]          # uploaded files + profile + classification
    financials: Financials           # historicals + projections as line-item × period grids of Val[float]
    mapping_log: list[MappingDecision]
    consideration: Consideration     # cash, shares, deferred, earn-out (each Val), total, terms
    identification: Identification   # list of intangibles: type, method, useful life, rationale
    fair_value: FairValue
    comparables: Comparables
    wacc: Wacc
    dcf: Dcf
    intangibles: Intangibles         # per-asset inputs + values read back from Excel
    assembly: Assembly               # goodwill, DTL, WARA, check results
    questions: list[Question]
    run_log: list[RunEvent]
```

Rules:

- State is saved as JSON after every agent step to `data/runs/<deal_id>/<run_ts>/state.json`, with an append-only `events.jsonl`.
- Analyst overrides set `status=overridden` and are never overwritten by an agent re-run.
- Answering a question writes the value, marks it `overridden`, and triggers a downstream re-run.

---

## 6. Orchestrator

- `graph.py` declares each agent's `reads` and `writes` (dotted paths) and derives the dependency graph from them:
  - data_entry → identification, wacc, fair_value, consideration_fv, dcf, mpeem, assembly
  - spa_reader → identification, wacc, fair_value, consideration_fv, dcf, assembly (via `consideration` and `deal.valuation_date`)
  - comparables → wacc → consideration_fv → dcf → rfr → mpeem
  - identification → rfr, mpeem
  - **rfr → mpeem**: the brand's post-tax royalty is a contributory asset charge inside customer relationships, so RFR must finish first
  - fair_value, consideration_fv, dcf, mpeem, rfr → assembly
  - Stages (parallel-safe groups): 1 data_entry, spa_reader, comparables · 2 identification, wacc, fair_value · 3 consideration_fv · 4 dcf · 5 rfr · 6 mpeem · 7 assembly
  - `ppa/agents/specs.py` holds each agent's responsibilities, inputs (with source), outputs, checks; `python -m ppa.tools.agent_tracker` regenerates the Agent Tracker workbook (one subsheet per agent + an I/O mapping sheet) from it.
- `runner.py` supports `run_all(deal_id)`, `run_agent(deal_id, name)` and `rerun_downstream(deal_id, changed_paths)`.
- If an agent's required inputs are missing or have unanswered *blocking* questions, it is marked `blocked`, the run continues with the other branches, and the workbook keeps placeholders.
- Runs are idempotent: same inputs give the same writes, apart from LLM variance, which is logged.

---

## 7. Agent contract

```python
class AgentResult(BaseModel):
    updates: dict[str, Any]          # dotted path -> Val / object (only within the agent's `writes`)
    questions: list[Question]
    notes: list[str]

class Agent(ABC):
    name: str
    reads: list[str]
    writes: list[str]
    required: list[str]              # subset of reads that must be filled to run
    def run(self, state: DealState, ctx: RunContext) -> AgentResult: ...
```

- The prompt for each agent lives in `prompt.md` next to it: its role, the inputs it receives, an output JSON schema, judgement rules, and when to ask instead of guess.
- Tools are plain Python functions exposed to the model through the provider's tool-calling, for example `read_sheet_range`, `search_pdf`, `get_profile`, `lookup_synonym`.
- The runner rejects writes outside `writes`.
- Every judgement (attrition rate, peer choice, royalty rate, useful life) needs `reasoning` and `sources`; without them, it is downgraded to `suggested`.

---

## 8. Agent specifications

### 8.1 Data entry (Tuesday demo, most important)

**Job:** turn whatever the client sent into GT's FSA P&L and FSA balance sheet (historicals) plus projections, reconciled, with questions for gaps.

Pipeline (deterministic code first, LLM only where needed):

1. **Profile** (`intake/profiler.py`) each workbook and sheet: used range, header rows, period labels and their axis (columns or rows), unit hints ("Rs. in lakhs", "₹ Cr", "USD '000", "in millions"), currency, fiscal year end, actuals vs estimates (A/E/F/P/"Budget"/"Projected"), merged cells, hidden sheets, subtotal rows.
2. **Classify** (`intake/classifier.py`) each sheet as `pnl`, `bs`, `cashflow`, `projections`, `customer_list`, `fixed_asset_register`, `notes`, `other`, using rules plus an LLM fallback. Record confidence.
3. **Map** (`intake/mapper.py`) each source line item to a canonical GT FSA line item from `config/fsa_line_items.yaml`:
   - exact or normalised match from `synonyms.yaml` and the client's `data/clients/<client>/mappings.yaml`
   - then fuzzy match (rapidfuzz ≥ 90 → medium confidence)
   - then the LLM with the canonical list, row context (neighbouring labels, subtotal position, sign), returning `canonical_id`, `confidence` and `reasoning`
   - Allow many-to-one (several source lines sum into one FSA line) and one-to-many only with analyst confirmation.
4. **Normalise** (`intake/normaliser.py`) to the deal's base unit and currency and GT's period labels (FY24A, FY25A, FY26E…). Fix sign conventions so expenses are consistently signed per the template's convention.
5. **Reconcile** (`intake/reconcile.py`), with tolerances from `checks.yaml`:
   - total assets = total liabilities + equity, each period
   - P&L subtotals add up (revenue − costs = EBITDA, etc.)
   - mapped totals equal source totals (nothing dropped or double-counted)
   - closing retained earnings ≈ opening + PAT − dividends (flag if not)
   - first projection year follows the last actual year; no gaps in periods
6. **Ask**: every low-confidence mapping, failed check, missing period or ambiguous unit becomes a question. Blocking examples: unit unknown, BS doesn't balance. Answers are saved to `data/clients/<client>/mappings.yaml` for reuse.

**Output:** `financials.historicals`, `financials.projections`, `mapping_log`, `supporting` (where the customer list, order book, headcount and fixed asset register are, for Identification / Fair value / MPEEM), `questions`. Written into the FSA P&L / FSA BS tabs of GT's template through the Excel engine.

### 8.2 SPA reader (Tuesday demo)

**Job:** extract from the SPA and deal documents: parties, acquisition/closing date, consideration components (cash at close, deferred, shares issued, earn-out/contingent consideration with its conditions, working-capital or net-debt adjustments, escrows/holdbacks), % acquired, and key terms. Each item gets a clause reference and a short quote.

- Search the PDF by section first (definitions, "Purchase Price", "Consideration", "Earn-out", "Adjustment"); do not dump the whole SPA into one prompt if it is long.
- Do not compute the fair value of an earn-out. Flag it as a question and an input for later.
- Output: `consideration`, `deal.valuation_date` (suggested), questions.

### 8.3 Identification (Tuesday demo)

**Job:** propose which intangibles exist and which method values each.

- Inputs: business description (from files or a question), revenue profile, customer list and backlog presence, SPA terms (non-compete clauses), industry.
- Output: for each candidate asset (customer relationships, order backlog, trade name, technology/software, non-compete), a recommend/not-recommend flag, method (MPEEM, relief-from-royalty, with-and-without, cost approach), indicative useful-life range, rationale, data needed, and questions.
- Rule: the primary revenue-generating intangible (usually customer relationships) uses MPEEM. Only one asset per deal may use MPEEM as primary; secondary MPEEM (backlog) is allowed with a short life.

### 8.4 Fair value (phase 2)
Propose step-ups for tangible assets and liabilities from the closing balance sheet, fixed asset register and any appraisal reports. Default to book value = fair value for working capital unless evidence says otherwise. All step-ups are `suggested` until confirmed.

### 8.5 Comparables (phase 2)
Read the analyst-uploaded peer export (Capital IQ / Bloomberg format; build a parser that tolerates column-name variants). Propose a peer set with inclusion/exclusion reasons, compute unlevered betas (Hamada: βU = βL / (1 + (1 − t)·D/E)) in tested Python, and report the median and mean unlevered beta and D/E.

### 8.6 WACC (phase 2)
Build Ke = Rf + βL·ERP + size premium + CSRP and Kd(1 − t), weighted at the target capital structure. Rf, ERP and size premium come from analyst input or an uploaded source with its date. CSRP is analyst judgement (the agent may suggest it with reasoning). Write the inputs; the template computes WACC.

### 8.7 DCF / BEV (phase 2)
Write the projection drivers, tax rate, terminal growth and discounting convention (read the convention from the template map; default mid-year) into the template. After recalculation, read back BEV and IRR and report the IRR − WACC gap with a plain-English explanation.

### 8.8 MPEEM intangibles (phase 3)
Customer relationships and order backlog: existing-customer revenue × (1 − attrition)^t, margin, tax, contributory asset charges (working capital, fixed assets, assembled workforce, trade name), discount rate (WACC + premium), TAB. Attrition comes from customer history (compute churn from the customer list when available) or an analyst question. Write the inputs; the template computes the values.

### 8.9 RFR intangibles (phase 3)
Trade name and technology: royalty rate (from an analyst-provided benchmark; suggest a range with reasoning), useful life, obsolescence, discount rate, TAB. Write the inputs.

### 8.11 Earn-out & consideration fair value (phase 2, `consideration_fv`)
Added after reviewing GT's master sheet (Consideration, Earnout and three earn-out discount-rate workpapers). Turns the SPA reader's contractual consideration into purchase consideration at fair value: the model structures each earn-out clause into a payoff (metric, period, thresholds, cap, payment date) with quotes; Python discounts deferred payments and holdbacks and values the earn-out (scenario or seeded Monte Carlo, metric-specific discount rates from WACC/Ke, operating-leverage adjustment). Output `consideration_fv` feeds the DCF IRR and Assembly's goodwill.

The SPA reader also reads files tagged `deal_doc` (funds flow, closing statement) and records stated payment dates (`due_date`). MPEEM owns the Workforce and Contributory Assets tabs as well as CR and CC.

### 8.10 Assembly and checks (phase 3)
Read back all values. Check: goodwill > 0, DTL computed, WARA within tolerance of WACC and IRR, allocation sums to consideration, every input cell filled or explicitly pending. Produce the follow-up/questions sheet in the workbook and a check report in the UI.

---

## 9. Excel engine

`template_map.yaml` maps deal-state paths to template cells. Example shape:

```yaml
template: "GT_PPA_Master.xlsx"        # file name only; real template lives in data/templates/ on the GT laptop
standard: ASC805
fields:
  financials.historicals.revenue:
    sheet: "FSA P&L"
    row_label: "Revenue from operations"   # locate row by label (robust to row inserts)
    period_header_row: 5                     # locate columns by period label
  consideration.cash_at_close:
    named_range: "Consideration_Cash"
  wacc.risk_free_rate:
    sheet: "WACC"
    cell: "D8"
placeholder_style:
  fill: "FFF2CC"
  comment_prefix: "PENDING: "
```

- `writer.py`: open the template copy, resolve each target (named range → label lookup → fixed cell), assert the target is not a formula, write the value, and set the number format if needed. For a `pending` value, apply the placeholder style and add a comment with the question text. Save to `data/runs/<deal>/<ts>/output.xlsx`.
- `recalc.py`: xlwings opens the workbook in Excel, calculates and saves. LibreOffice does a headless round-trip. Both have a timeout.
- `reader.py`: read the computed result cells declared under `outputs:` in the map.
- Until the GT template is mapped, the engine is tested on `fixtures/synthetic/acme_solved/template.xlsx`.

---

## 10. Web UI (FastAPI + Jinja2 + HTMX)

Pages:

1. **Deals**: list and create (name, target, standard, currency, base unit).
2. **Deal workspace** with panels:
   - **Files**: upload multiple files; each shows its profile (units, periods, orientation) and sheet classifications, with the option to override.
   - **Mappings**: table of source line → FSA line, confidence colour, editable dropdown; filter to low confidence.
   - **Questions**: grouped by agent, blocking first; answer inline, which triggers a downstream re-run.
   - **Agents**: status board for the 11 agents (not run / running / done / blocked / error), shown in dependency order, with the last run time and notes.
   - **Workbook**: download the latest output.xlsx; list placeholder cells.
3. **Run log**: events and LLM calls (tokens, latency, cost).

Keep it plain and fast. New screens are React, prebuilt (section 2).

---

## 11. Structure dump tool (run on the GT laptop)

`python -m ppa.tools.structure_dump <path.xlsx> --out data/dumps/<name>.json [--mask-labels]`

For each sheet it outputs: name, visibility, used range, header rows and detected periods, the row labels in the first 3 text columns, input cells (constants) vs formula cells, each formula in normalised R1C1 form with repeated formulas collapsed, named ranges, cross-sheet references (a graph of which sheet feeds which), and hard-coded numbers inside formulas.

- **It never outputs numeric cell values.**
- With `--mask-labels`, it replaces label text with stable hashes, so the structure can be shared without content if GT allows.
- Also write a human-readable `.md` summary, one paragraph per sheet.

On the GT laptop, use the dumps of the Case A master sheet and the Case B FSA template to fill `template_map.yaml`, `fsa_line_items.yaml` and `docs/assumptions.md`.

---

## 12. Synthetic fixtures (dev machine)

`python -m ppa.tools.make_synthetic` generates clearly fictional data for "Acme Components Pvt Ltd" acquired by "Zenith Holdings Inc":

- `acme_minimal/`: one messy workbook. P&L in ₹ lakh with periods across columns; balance sheet in ₹ with periods down rows; odd labels ("Sundry Debtors", "Turnover", "Employee benefit exp."); a hidden sheet; one subtotal row that doesn't add up (to test reconciliation); no projections.
- `acme_full/`: several files. 3 years of actuals in a different layout, a 7-year projections workbook in ₹ crore, a customer list with revenue by customer by year (for attrition), a fixed asset register, and a fake SPA as PDF and DOCX with cash consideration, deferred consideration and an earn-out clause.
- `acme_solved/`: a small but complete PPA workbook with live formulas (FSA P&L, FSA BS, WACC, DCF, MPEEM, RFR, allocation, checks), built so the template map and regression harness can be tested end to end.

Fixtures are committed and must look nothing like real GT clients.

---

## 13. Testing

- Unit tests: unit/period detection, normaliser conversions, every reconciliation check, the beta unlever/relever and TAB helpers, writer refusing to overwrite formulas, provider adapter schema validation (with a mocked LLM).
- Golden test: run the pipeline on `acme_minimal` and `acme_full` with a recorded-LLM mode (cassettes) for deterministic CI, then diff output cells against expected values with a tolerance.
- Regression harness (`tests/regression/compare_workbooks.py`): compare two workbooks cell by cell over declared output ranges and report mismatches. This will be used on the GT laptop against the Case A master sheet; the result stays local.

---

## 14. Milestones and acceptance criteria

Build in order. Stop after each one and report.

**M0: Scaffold.** Repo layout, requirements, `.env.example`, provider adapter with a mocked provider, pre-commit data guard, `run.sh`/`run.bat`, empty FastAPI app.
✔ `pytest` passes; app starts; committing a stray `.xlsx` is blocked.

**M1: State + Excel engine + tools.** Deal-state models and store, `template_map.yaml` format, writer/recalc/reader, `structure_dump`, `make_synthetic`.
✔ Fixtures generate; structure dump of `acme_solved` is correct and contains no numbers; the writer fills mapped inputs, refuses formula cells, styles placeholders; LibreOffice recalc reads back a computed goodwill.

**M2: Data entry agent.** Full intake pipeline plus the agent.
✔ On `acme_minimal`: units and orientation detected, ≥ 90% of lines mapped with high or medium confidence, the planted subtotal error caught as a question, FSA tabs written with placeholders for gaps. On `acme_full`: historicals and projections merged across files with consistent units.

**M3: UI.** Deals, upload, files, mappings edit, questions answer → re-run, agent board, download.
✔ The full demo flow works in the browser on `acme_minimal` with no terminal steps.

**M4: SPA reader + identification.**
✔ On the fake SPA: every consideration component extracted with clause references; earn-out flagged; identification proposes customer relationships (MPEEM), backlog and trade name with rationale and questions.

**M5: GT laptop adaptation** (performed by the coding agent running on the GT laptop; see section 15).
✔ Case B runs through data entry into GT's real FSA P&L / FSA BS template.

**M6: Phase 2 agents** (comparables, WACC, DCF, fair value). ✔ Case C runs through to BEV and IRR.

**M7: Phase 3 agents** (MPEEM, RFR, assembly). ✔ Regression against the Case A master sheet within the agreed tolerance.

---

## 15. Instructions for the session on the GT laptop

**Start with `docs/LAPTOP_HANDOFF.md`**: current build status, this session's scope and exact steps.

Case labels (the real names are known on the GT laptop and never written in tracked files): **Case A** = the completed reference PPA master sheet (output-only); **Case B** = the minimal-inputs case with GT's blank FSA template; **Case C** = the full-client-inputs case.

When this repo is cloned onto the GT laptop and you are running there:

1. Confirm the environment: Python version, pip through the proxy, which LLM endpoint is reachable, whether desktop Excel is installed (set `RECALC_BACKEND=xlwings`). Update the README with anything learned.
2. Real files are in `data/clients/` and `data/templates/`. Never copy their contents, names or numbers into tracked files.
3. Run `structure_dump` on:
   - **Case A master sheet** (the output-only reference): produce `docs/case_a_tab_map.md` (local, gitignored copy) describing each tab, its inputs, its formula chain to goodwill, and which agent owns each input.
   - **Case B GT template** (FSA P&L / FSA BS): build `config/fsa_line_items.yaml` and the FSA section of `template_map.yaml`.
4. Run the data entry agent on **Case B** (minimal inputs). Fix intake issues in generic code, add generic synonyms to `config/synonyms.yaml`, and keep client-specific mappings in `data/clients/<client>/mappings.yaml`.
5. Then run **Case C** (full client inputs) through data entry, the SPA reader (if an SPA is present) and identification.
6. This machine cannot push. Put template mappings, FSA line items and synonyms learned here in `local/` (gitignored). Export any code fix as a patch to `data/patches/` and summarise it in `data/patches/README.md` so it can be carried back and re-applied on the dev machine. Never include client-derived text in a patch.
7. To understand the reference workbooks, read them directly with openpyxl (formulas and values), and explain them in plain English using section 17's glossary. Do not rely on screenshots: they show values, not formulas.

---

## 16. Working rules

- When a valuation convention is unclear (mid-year discounting, tax rate source, CAC method, TAB life), do not guess silently. Pick the most common practice, record it in `docs/assumptions.md` with a reason, and make it configurable.
- Keep agent prompts short and specific. Put domain rules in `prompt.md` and deterministic logic in Python.
- Prefer small, reviewable commits with clear messages.
- Do not add agents beyond the eleven listed without asking.
- Log every LLM call (agent, purpose, tokens, latency) so cost per deal can be reported.
- If something in this file conflicts with what the GT templates actually do, the templates win. Update this file and `docs/assumptions.md` to match.

---

## 17. Quick glossary

SPA: share purchase agreement · Consideration: price paid · Earn-out: contingent future payment · FSA P&L / BS: GT's standardised financial statement analysis sheets · PFI: projected financial information · EBITDA: operating profit before D&A · NWC: net working capital · FCFF: free cash flow to firm · DCF: discounted cash flow · BEV: business enterprise value · IRR: rate at which DCF value = price · WACC: weighted average cost of capital · CAPM: Ke = Rf + β·ERP + premiums · Rf: risk-free rate · ERP: equity risk premium · CSRP: company-specific risk premium · Beta (levered/unlevered): market sensitivity with/without debt · MPEEM: multi-period excess earnings method · Attrition: annual customer loss · CAC: contributory asset charge · RFR: relief from royalty · TAB: tax amortisation benefit · DTL: deferred tax liability · WARA: weighted average return on assets · Goodwill: residual after all identifiable assets.
