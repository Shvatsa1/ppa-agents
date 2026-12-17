# PPA Workbench

Multi-agent assistant that fills GT's PPA template from client files. Spec: `CLAUDE.md`.
Built and ready to vet: **Data Entry** and **SPA Reader**. The other nine agents are specified
(`ppa/agents/specs.py`) but not built yet.

## Dev machine (macOS/Linux)

```sh
./run.sh                      # creates .venv on first run, installs deps, serves http://127.0.0.1:8000
.venv/bin/python -m pytest -q
.venv/bin/python -m ppa.llm.selftest      # one real model call (~$0.01)
git config core.hooksPath .githooks   # once per clone: enables the data guard
```

Needs Python 3.11+ (on this Mac: `PYTHON=~/.local/bin/python3.13 ./run.sh`).

## GT laptop (Windows, Command Prompt)

Coding agent on the laptop: start with `docs/LAPTOP_HANDOFF.md`.

**Get the code** (either way):
- `git clone <repo url>` (preferred: lets you `git pull` updates and export patches), or
- on GitHub, **Code → Download ZIP**, then extract it to e.g. `C:\Users\<you>\ppa-agents`.
  (A ZIP has no git history: to update, download a fresh ZIP and copy your `local\` and `data\` folders across.)

**Set up**
1. Copy `.env.example` to `local\.env`; set `LLM_PROVIDER=claude_code`, `CLAUDE_CODE_PATH` if `claude` is not
   on PATH, `RECALC_BACKEND=xlwings`, and `HTTPS_PROXY`/`CA_BUNDLE` if needed.
2. Double-click `run.bat` (or run it from Command Prompt). No PowerShell, no Docker, no Node.
3. Check model access (one tiny call, prints cost and latency): `.venv\Scripts\python.exe -m ppa.llm.selftest`
4. Open http://127.0.0.1:8000.

**Scanned PDFs**: scanned statements are sent to the model as page images; nothing extra is installed. A scanned SPA
asks for a text version unless the optional OCR is installed by hand
(`.venv\Scripts\python.exe -m pip install -r requirements-ocr.txt`). Turn it off again with `OCR=off` in `local\.env`.

**Create a deal**: only the name is required. Set *Client* to a short code (mapping fixes are remembered per
code), *Base unit* to the unit GT's FSA uses, and leave *Valuation date* blank if unknown (the SPA Reader suggests it).

**Vet the two agents**
1. Warm-up on fictional data: create a deal and upload everything in `fixtures\synthetic\fresh_case\`
   (expected results in its `README.txt`), or use the demo buttons on the home page.
2. Real case: create a deal, upload the client files, plus the SPA (tag "SPA"). GT's blank FSA template is in
   `templates\` and is used automatically (uploading a file tagged "GT template" overrides it). Click **Run all agents**, answer the questions, download the workbook and compare it
   with GT's filled version.
3. Real files stay under `data\` (gitignored). Note what is wrong; mapping fixes saved in the UI are remembered
   per client.
4. Code fixes made on the laptop: `git diff > data\patches\<yyyymmdd>-<topic>.patch`, then carry the patch back
   (never include client names or numbers in a patch).

**Agent Tracker workbook**: `.venv\Scripts\python.exe -m ppa.tools.agent_tracker --out data\Agent_Tracker.xlsx`
regenerates it from the code (one sheet per agent, I/O mapping, external inputs).

## Testing a new company (any machine)

1. `git clone https://github.com/Nishant8917/ppa-agents.git` (or `git pull`), then `git config core.hooksPath .githooks`.
2. Copy `.env.example` to `local/.env`. Model access, one of: Claude Code installed and signed in
   (`LLM_PROVIDER=claude_code`), or `LLM_PROVIDER=anthropic` with `ANTHROPIC_API_KEY`, or OpenAI models:
   `LLM_PROVIDER=azure_openai` with the endpoint, key and deployment names, or `LLM_PROVIDER=openai_compat`
   with `OPENAI_COMPAT_API_KEY` and `LLM_MODEL_MAPPING` / `LLM_MODEL_JUDGEMENT` set to model ids (see
   `.env.example`). Check access with `python -m ppa.llm.selftest`. With `mock` there is no
   model: lines the synonym list can't place become questions.
3. Start: `./run.sh` (Mac/Linux) or `run.bat` (Windows), open http://127.0.0.1:8000.
4. New deal → name, currency, base unit (e.g. INR lakh) → upload the company's statements (Excel or PDF annual
   report) and any projections / business plan → **Run** Data Entry → answer questions → download `output.xlsx`.
5. Check: FSA P&L / FSA BS figures and years, the BS check row ≈ 0, the Master Data tab's sources, Link Check (0 figures typed, largest difference 0), projections in
   the projection columns. Report issues by FSA line and year; keep client files under `data/` and out of the repo.
6. Customer attrition: upload the customer-wise revenue file (Excel or CSV, any layout) and tag it
   **Customer list**; **Run**. The Customer Attrition & Relationships agent reads it, merges exact duplicate names
   (other likely duplicates come up as questions to confirm), ties the customer total to FSA revenue, and writes
   `model.xlsx` (the full GT model: Data Entry's sheets plus the Attrition sheet) next to `output.xlsx` in the run
   folder. Settings in `local/.env`: `CR_LOST_RULE` (`template`, default; `first_drop`; `gt_next_year`),
   `PPA_MODEL_TEMPLATE` (another full model file), `RECALC_BACKEND=xlwings` to recalculate and check `model.xlsx`
   in desktop Excel.

## Checking a figure (evidence)

Every number in the deal's **Financial statements** section is clickable. The evidence panel shows the Master Data
rows the workbook adds up for that cell (or GT's formula, for a total), the source file with its sheet and cell or
PDF page and line, how the line was mapped and why, and a preview of the document with the figure highlighted.
**Documents** (top bar) opens any uploaded Excel or PDF with everything taken from it highlighted, and lists where
each line went. A figure's panel can be shared with **Copy link**.

## Where things live

| Path | What |
|---|---|
| `templates/` | GT's blank FSA template (committed with GT's approval; cleaned by `ppa.tools.sanitize_template`) |
| `app/` | FastAPI + Jinja2 + vendored HTMX UI, in GT's brand palette. The logo is not in the repo: put it at `local/brand/logo.svg` (the header shows a text wordmark without it) |
| `app/evidence.py` | evidence trail: source locations, spreadsheet and PDF previews with highlights |
| `ppa/agents/` | eleven agents (`specs.py` = responsibilities/inputs/outputs; `data_entry`, `spa_reader` built) |
| `ppa/orchestrator/` | dependency graph (from reads/writes) and runner |
| `ppa/state/` | deal-state models and JSON store under `data/runs/<deal>/` |
| `ppa/intake/` | profiler, classifier, table extraction, mapper, units, reconciliation, document text |
| `ppa/tools/` | `structure_dump`, `agent_tracker`, `make_synthetic`, `make_fresh_case`, `data_guard` |
| `config/` → `local/` | tracked defaults, overridden by the gitignored laptop overlay |
