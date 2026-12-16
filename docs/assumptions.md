# Assumptions

Conventions chosen where GT's practice was not yet confirmed. Each is configurable or easy to change.

## Agent workflow (from GT's master-sheet structure, Dec 2026)

- **Eleven agents, not ten.** Earn-out valuation (Consideration, Earnout and its discount-rate workpapers)
  had no owner, and the DCF's IRR is solved against total consideration including the earn-out. Added
  `consideration_fv` (CLAUDE.md 8.11).
- **RFR runs before MPEEM.** Customer relationships carry a brand contributory asset charge at the
  post-tax royalty rate, so `mpeem` reads `intangibles.rfr`.
- **Earn-out discount rates come from WACC/Ke, not the IRR.** This breaks the potential circularity
  (IRR needs consideration at FV). If GT derives them from the IRR, a second pass is needed.
- **The assembled workforce is an input, not a charge the agent computes.** `contributory_assets` writes
  headcount and annual pay to Appendix 2 and each grade's parameters to Inputs_v2. The Workforce sheet
  computes the replacement cost. That cost is a contributory asset charge; the workforce itself stays in
  goodwill.
- **Data Entry only inventories supporting schedules** (customer list, order book, headcount, fixed asset
  register); the consuming agent parses them, so nothing is processed twice.
- **Single tax rate source:** `wacc.capital_structure.tax_rate`, analyst-confirmed, read by DCF, RFR, MPEEM.
- **Non-compete (with-and-without)** has no owning agent yet; analyst enters the value until agreed.
- **No DTL line in the allocation** in GT's sheet: Assembly follows the template, not CLAUDE.md's default.

## FSA layout (from screenshots of GT's populated FSA template, 8 Dec 2026)
- `config/fsa_line_items.yaml` follows GT's FSA-PL and FSA -BS row order and wording; the generated workbook
  reproduces GT's layout (header band on row 10, labels in column B, BS rows 11–79, BS Check on row 79).
- Client revenue goes to **Revenue Segment 1**; "other operating income" folds into it (GT has no separate row).
  Segments 2/3 are filled only when the analyst re-maps lines in the UI.
- Operating expenses are written **negative** on FSA-PL (GT's EBITDA = Total Revenue + Total Expenses);
  depreciation, finance cost and tax are written positive. Verify with `structure_dump` on the real template.
- Total D&A goes to **Depreciation on PPE** and total finance cost to **Finance Cost other than ROU**; ROU
  depreciation/interest stay blank unless the client splits them (EBITDA pre/post Ind AS then differ).
- Net deferred tax goes to **DTL** (a credit appears negative); DTA is left for the analyst.
- Exceptional items have no GT row: kept so the client's PBT reconciles, and listed as "no template row".
- Other bank balances / fixed deposits fold into **Cash and cash equivalents**.
- A file that gives only a total (e.g. one "Tax" line, or only "Total expenses") is carried on that total's
  main input line (Current tax / Other expenses) so the statements still add up; the cell comment says so.
- Expense detail rows between Total Revenue and EBITDA are not visible on GT's screenshots; the generic
  Schedule III lines are used until the real template's hidden rows are dumped.

## Notes to accounts (face line -> constituents)
- Notes are read from sheets named Notes/Schedules, or tables whose headings are "Note 12 …". Rows are grouped
  by the note heading; "Total" rows are used only as a check.
- A note is linked to a face line by note number (a "Note" column, or "(Note 12)" in the label); without a
  number, by the note title matching the face label.
- Note lines replace the face line only in years where they add up to it (Python, within rounding of 0.5 in
  the source unit). Otherwise the face amount is kept for that year and the analyst is asked.
- Note lines may move only to GT rows in the same statement section as the face line (e.g. Other current
  liabilities -> Salary payables / Accrued Expenses / Unearned revenues). Operating-expense notes keep the
  client's classification (e.g. "Other expenses" breakdown stays on Other expenses). A note line with no closer
  GT row, or a low-confidence model suggestion, stays on the face line's row.
- The breakdown is written as cell comments in the workbook (source cell in the notes + the lines summed);
  nothing is written into GT's column Q, whose contents on the real template are not yet known.

## Revenue segments named after the client's streams
- GT's "Revenue Segment 1/2/3" labels are placeholders that analysts overwrite with the target's revenue streams. The Data Entry agent does the same: each distinct line mapped to revenue (a face line, or the note breakdown such as "Rendering of services" / "Sale of traded goods") is a stream, and its name is written into the segment's label cell.
- This is the one exception to "never rename anything in the template": it only touches the three segment label cells, only if they hold a constant (never a formula), and adds a comment with the original label. Turn it off per template with `fsa: pnl: name_segments: false` in `local/template_map.yaml`.
- Stream identity across years/files: the label without enumerators and "(Note n)", normalised, with revenue/income/sales/turnover treated as the same word; generic totals ("Revenue from operations", "Turnover") count as one stream.
- Order: latest actual year first. More streams than free rows: the first ones get their own row, the rest share the last row ("Other: …"). A segment the analyst mapped explicitly is kept.
- A year with only a generic total while other years have a breakdown goes on Segment 1, and the run notes say so.
- When several files give the same year with matching totals (e.g. a face-only PDF and the same statements with notes), the most detailed source (most lines) is used.

## Annual-report PDFs (Schedule III statements + notes)
- Dates like "March 31, 2025" / "31st March, 2025" are one period (FY25 for a March year end).
- A note number printed between the label and the figures ("Revenue from operations 21 …", "3 & 32", "6 (ii)") is the row's note reference. Only a plain single number links to a note; "6 (ii)" (part of a note) or "3 & 32" (several notes) keep the face amount.
- Statement pages are classified by their own title (balance sheet / profit and loss / cash flow; changes in equity is not read as a balance sheet). Signature blocks and "accompanying notes" lines end a statement.
- From the first "Notes forming part of the financial statements" page on, pages are notes. A note starts at "21. REVENUE FROM OPERATIONS"; its main breakdown ends at the first unlabelled figure line (the note total). Disaggregations after that (by segment, geography, project type) are not used for the split.

## GT FSA template + Master Data sheet (Dec 2026, agreed with GT)
- GT's FSA template file is the authority. It lives in `data/templates/` (never committed) and is picked up automatically; an upload tagged "GT template" takes precedence.
- The workbook we produce = GT's two sheets, unchanged, plus added sheets: the client's own files, Link Check and Client Files (see "Client files inside the workbook") and **Master Data**: every client line item as reported (label, heading, figures per year in the deal unit, source file/page, review note) and the FSA line it feeds.
- FSA input cells hold `SUMIFS` links to Master Data by FSA line, so the FSA sheets always equal Master Data. To move a line, change its FSA line (dropdown) in Master Data. Blank FSA line = not used (client totals and unused lines are listed, greyed).
- Only these cells in GT's sheets are written: input cells that are not formulas, the first-year cell C10 on each sheet (every other year header is `=previous+1`), and the Revenue Segment 1/2/3 label cells (stream names, agreed).
- Years: the latest actual year sits in the last actual column (G), because the first projection column is `=G10+1`; with fewer than 5 actual years the leftmost actual columns stay empty.
- Signs: GT's formulas add every line as a positive number (Gross Margin = Revenue - COGS; PBT = EBIT + Other Income - Finance Cost; Total Tax = Current - DTA + DTL), so all values are positive magnitudes.
- Exceptional items have no row: shown on Other Income (negative when a cost) and flagged.
- Questions: only what blocks the work (unit unknown, balance sheet doesn't balance, PAT doesn't match, a material line fits nowhere). Low-confidence mappings, notes that don't add up and client arithmetic slips are flagged in the Review column instead.
- Template observations (not changed by us): FSA-PL subtotals have formulas only from column F; FSA -BS rows 60/76/77 (total non-current liabilities, total current liabilities, total equity & liabilities) have no formulas, so BS Check shows a difference until GT fills them; A1:A4 show #REF!. Saving through openpyxl drops the stored printer settings (page setup); everything else round-trips.
- Only the Data Entry agent is active in the app. The SPA reader was removed (deferred by GT); the 11-agent plan stays in `ppa/agents/specs.py` for the Agent Tracker.

## Listed-company historicals and segment tables
- Historicals for a listed company come from its published, audited filings (e.g. the year-end "Consolidated Financial Results" PDF on the company's site / BSE / NSE), saved under `data/clients/<client>/public/` and uploaded like any client file. Figures are never typed from memory. Use consolidated statements when the plan is consolidated.
- Exchange-filing PDFs: quarter columns before the year columns are ignored (the year-ended columns are the last ones); some PDFs draw a space glyph on top of a digit ("1 7,407"), which the reader drops.
- Revenue/results by segment (a "Segments" sheet, or a segment-wise block in a filing) are listed in Master Data as reference rows in the unit and currency the file uses (e.g. USD mn, with the file's assumed rate). They feed no FSA cell; GT's revenue rows stay in the deal currency.
- A year marked "Actual" anywhere (e.g. the plan's P&L) is treated as actual in every statement.

## Blank subtotal cells in GT's FSA-PL (decided: copy GT's own formulas)

GT's FSA template has its P&L subtotal formulas (Total Revenue, Gross Margin, Total Expenses, EBITDA,
EBITDA pre Ind AS, EBIT, PBT, Total Tax, PAT) only from the fourth actual-year column onward; the first
three year columns are empty, so the early actual years showed line items but no totals. Agreed with the
analyst: the writer copies each row's own formula into the *empty* cells of the same year block, shifted
exactly as Excel's fill would. Guards: only rows that already carry a formula in that block; only cells
that are completely empty (inputs, "Na" and text are left alone); never a formula that would point left of
the block (a first-year "change" cell GT left blank on purpose). FSA-PL only by default; the BS is left
as GT built it (rows with no formula at all, e.g. Total Non-Current liabilities, are not invented).
Switch off per template with `complete_subtotals: false` under `fsa.pnl` in template_map.yaml. Every
completed cell is listed in the run's workbook report.

## Stored formula results (why the FSA sheets showed 0)

openpyxl saves formulas without results. Desktop Excel with editing enabled recalculates on open, but
Protected View (every downloaded file), Quick Look and browser/IDE previews only show stored results, so
every FSA cell read 0. After saving, `ppa/excel/calc.py` evaluates the workbook's formulas in plain Python
(the shapes GT's template uses: references, arithmetic, SUM/SUMIF/SUMIFS/AVERAGE/MEDIAN/MAX/MIN) and stores
each result beside its formula. The formulas are unchanged and Excel still recalculates fully on load; a
formula outside that scope keeps no stored result rather than a guessed one.

## Plans with several cases, footnoted units, single "Net worth" lines

- **Scenarios.** When one file carries the same statement more than once, labelled as cases (sheet name or
  title: "Base case", "Bear case", "Upside scenario", "Plan summary (Base)"...), the base case feeds GT's
  FSA; the other cases are listed in Master Data as reference rows in their own unit (heading "<Case> case
  (not used)") and are never summed. If a case restates an actual year differently, its Review cell says
  so. Only when no case is called "base" is the analyst asked which one to use (non-blocking).
- **Unit in a footnote.** When nothing above a table states its unit, a note under it ("All figures in
  ₹ lakh unless stated") is used. Each table keeps its own unit, so a file with the P&L in ₹ lakh and the
  balance sheet in ₹ mn is converted correctly.
- **Net worth given as one figure.** Total Equity is a subtotal in GT's template. When a file gives only the
  total (no share capital / other equity split), it is carried in Other Equity, the same way a single "Tax"
  line is carried in Current tax.
- **Revenue row name.** With one revenue stream, the row takes the wording used in most years, so a plan's
  bare "Revenue" doesn't replace the audited accounts' "Revenue from operations".

## Missing BS totals, note breakdowns and explained gaps

- **BS total rows with no formula.** GT's FSA-BS has no formula in Total Non-Current liabilities, Total
  Current liabilities and Total Equity & Liabilities, so BS Check compared assets with nothing. A total row
  that is empty in every year gets `=SUM(...)` over its component rows, in GT's own style (as Total Current
  Assets is written), built from the catalog's subtotal definition. Never written over anything.
- **Note breakdowns must add up exactly.** A face line is split into its note lines only if they add up to
  within rounding (half a unit of the face figure), not the general 0.1% tolerance. Lines printed after the
  breakdown is complete (ageing tables, disaggregation by geography) are left out: when the first k note
  lines already equal the face amount in every year, only those are used.
- **Gaps the client explains.** When the client's own note under a table names a one-off / exceptional item
  for a total in the year(s) where that total differs from its lines, no question is asked. The FSA keeps
  the total built from the lines (before the one-off); Master Data lists the difference, worked out from the
  client's two figures, with the note quoted.

## Consideration and earn-out (spec 08, 14 Dec 2026)

GT has not confirmed the three open points in the spec (holdback discount rate, volatility basis, monthly or annual paths). Until then:

- Holdbacks and non-contingent deferred payments use `config/consideration.yaml` `fixed_payment_rate`, default the acquirer's pre-tax cost of debt at the tenor nearest the payment. The rate is the consultant's answer. It is never filled from a Treasury yield. A payable working-capital true-up is stored as a negative amount on Inputs_v2 C85; that row is outside total consideration.
- Year fractions divide day count by 365, the same divisor as Operational Leverage Q23. The simulation steps once a year. `t_mid` is the midpoint of the earn-out year: halfway from the valuation date to the first period end, then halfway between successive period ends.
- Revenue and EBITDA shocks are correlated at `revenue_ebitda_correlation` (default 1). EBITDA volatility is revenue volatility times `1 + (Operational Leverage H28 / H29)` when both calculated values are present. Weekly equity volatility, when a pack is available, is annualised with sqrt(52) before it is multiplied by E/(D+E), because the simulation's sigma is annual.
- A catch-up pays the gap between the sum of the annual caps and what the annual tranches paid on that path, when the cumulative metric meets the cumulative target, and caps the gap at the catch-up maximum. A linear catch-up scales that gap by where the cumulative metric sits between the cumulative threshold and the cumulative target.
- Management-case and discount-rate cells are formulas. The in-memory model build does not calculate them, so a number already on that workbook is used and a formula cell is taken from the saved model when a calculated value is stored there.

## GT's blank FSA template in the repo (9 Dec 2026)

GT approved committing its blank FSA template. It lives in `templates/GT_FSA_Template.xlsx` and is used when no
template is uploaded and none is in `data/templates/`. The file as received carried hidden traces of older
engagements (85 external workbook links, ~3,600 stale named ranges, a SharePoint path, author name), none used by
any cell. `python -m ppa.tools.sanitize_template` removes them by editing the package XML only; sheets, cells,
formulas and styles are unchanged (verified cell by cell, and a real-case rerun gives identical figures).
Any future template version must go through the same tool before it is committed.

## Excel workspace (Dec 2026)

- **Typed-over figures keep the original.** Input figures can be changed in the preview with a reason; formulas stay locked. If one client line feeds the FSA cell, that line's Master Data figure changes and its Review column says what it was. If several lines (or none) feed it, an "Analyst adjustment" row carries the difference and the client's lines stay as they are. The FSA cell keeps its SUMIFS link either way. Edits are stored apart from the agent's output (`ppa/state/edits.py`), survive re-runs and can be undone.
- **Edits re-test the checks in code.** Subtotal and balance checks are recomputed at once, without the model. An edit that opens a P&L gap shows as a failed check, not as a question about the client's file; an unbalanced balance sheet always raises its blocking question.
- **An edit whose base moved is flagged.** If a re-mapping later changes the figure under an edit, the analyst is asked to keep or undo it.
- **The model's placements are kept between runs** (`model_answers.json` in the deal folder). A line is asked again only if its table, label, heading, neighbours, figures or the prompt changed, so confirming one line never moves another.
- **No changes while a run is in progress.** A run saves the state it started from, so answers, mappings and edits are refused until it ends.
- **One card per problem.** Failed checks are grouped (`ppa/state/issues.py`): a total whose gap only repeats one above it (EBIT, PBT, PAT after EBITDA) is folded into the first, and both balance sheet totals are folded into the balance. A gap counts as "the same" within 2% of itself, because client plans round each line.
- **A fix is suggested only with evidence.** The change is tried on the figures in code, and offered only if it closes the gap in every failing year and breaks no other check. Amounts must match within 0.2% (or 0.11 for rounding), much tighter than the check tolerance. Otherwise the card names what looks missing or zero and says to ask the client.
- **Unbalanced balance sheet: draft only.** The draft can always be downloaded, with "DRAFT_does-not-balance" in its name and a red note on Master Data. The final workbook is held back until the gap is fixed or accepted with a reason. Other failed checks do not block it.
- **An acceptance covers the gap it was given for.** The reason is written on Master Data. If the gap changes, the problem is open again. It can be taken back.
- **A check's evidence is the client's reported total**, at the exact cell (or page and line) for the failing year, not the first line under it.
- **Profit lines with the statement's own numbering** ("3 Profit before tax") are results, not lines to add into the next total.
- **Line mapping shows Master Data's rows.** The same line read from several files is one row, and moving it moves it for every file.

## Client files inside the workbook (Dec 2026)
- **The chain is live:** client tab (C1, C2, ...) -> Master Data -> FSA-PL / FSA -BS. Every step is a formula. GT's two sheets, their formulas and their figures are unchanged by it. GT's sheets stay first; the added tabs follow.
- **Excel files are copied cell for cell at the same addresses**, so D16 in the tab is D16 in the client's file. Results are copied, not the client's own formulas: those can point at other files, and what was read must stay what was sent. Every visible sheet is copied, also those that feed nothing (order book, customer list). Hidden sheets are not read or copied; Client Files lists them. Limit: 5,000 rows and 100 columns per sheet.
- **A figure the client typed as text** ("1,204.5", "(45)", "-") becomes a number in the tab, because Excel cannot calculate with text. Client Files counts them.
- **PDFs are converted line by line:** one tab per PDF, one row per printed line with its page and line number, each figure in its own cell under its year. Columns that are not full years (quarters) are kept as "Other column". Up to 40 pages are converted in full; for longer PDFs only the pages with a table. Scans without text are not converted.
- **Units:** a figure in another unit is multiplied by a cell on Client Files (e.g. `=100000/1000000` for lakh to million), never by a number hidden in the formula. No exchange rate is assumed: USD reference rows stay in USD.
- **Signs:** where GT's sheet needs the opposite sign, the link starts with a minus.
- **A wrong link is never written.** Before writing, the client cells must give exactly the figure the agent read. If not (the file was replaced after the run, say), the figure stays typed, in blue, and Link Check says why. After writing, the whole workbook is worked out again from the client tabs and compared with the agent's figures.
- **Link Check** has two live tables: the client's own totals against GT's totals, and every Master Data figure against the figure read. A difference in the first is the client's rounding, lines that do not add up in the client's file, or an open mapping.
- **Figures the analyst types over** stay typed in Master Data. Link Check keeps the client's figure and its cell.
- **Colours:** green text = link to another sheet, blue text = typed figure, green fill in a client tab = feeds the FSA.
- Deal documents (SPA, funds flow) are not copied: they hold no P&L or balance sheet lines.
## Assembled workforce (employee file)

- An employee is in the workforce when they joined on or before the valuation date and left after it, or have
  no exit date. An exit on the valuation date is out. A date written as numbers, with both parts 12 or less,
  is read as day-month-year. If the first number is above 12 it is day-month-year; if the second is above 12
  it is month-day-year.
- Contractors, consultants and interns are left out until the consultant's answer starts with "Include".
- Pay is annualised from the column heading. "Monthly" wins over "CTC" when both words are in the heading.
  When the heading says nothing, the scale (annual or monthly, and units, thousands or lakh) is the one
  within 25% of the last actual year's employee cost, taken as a positive amount in the deal's currency.
  Millions and crores are used only when the heading says so. A stated scale that misses the 25% band is
  still used, and the gap is a non-blocking question.
- Currency comes from a currency column, otherwise from the entity name. The longest matching token wins,
  so "Pvt Ltd" is rupees rather than pounds. A foreign amount needs a rate stated in the file or answered
  as `USD=83.2`. A rate below 1 is ignored.
- Designations or bands become four grades, grade 1 the most senior. The mapping stays a suggestion until
  the consultant confirms it, or the run is set to approve the workforce without that question. Fewer than
  four groups leave the spare grades blank. Median pay that rises towards the junior grades is reported and
  not corrected. A later row with a duplicate employee id is dropped.
- A sheet that is already one row per grade (a headcount above 1 and no employee id) is summed as groups.
  When the pay heading says "total", that amount is the group's pay.
- Grade parameters left blank in the policy are not written. One non-blocking question asks for the sixteen
  numbers. The template reads a blank as zero. An empty grade is left blank; zero headcount is written only
  when the consultant asks for it, because pay divided by zero is the error the sheet shows, and that is
  reported in the run notes.
- Only confirmed amounts are written into the workbook. The check of the assembled-workforce total uses
  `assemble`, which builds the model in memory, and then reads the Workforce total back.

## Order book stub (spec 06)

- The stub is the valuation date through the next fiscal year-end, both days included. A column that
  crosses that window is split by the share of its days inside it. The template counts
  `next year-end − start` for discounting on the customer-contracts sheet; this agent does not write
  that cell.
- A month header is that month. `FY26`, `2025-26` and a bare year are the fiscal year ending in that
  year, using the deal's fiscal year-end. There is no default year-end.
- A column with no period is not allocated until the consultant says it is all in the stub, or gives
  the split. Revenue dated before the valuation date is not written into the order-book total.
- With no unit caption, the printed figures are taken as the deal's base unit when that stays within
  150% of last actual revenue for the same fraction of the year, and the consultant is asked to confirm
  that unit and the figure. A result above that is asked, not written.

## Customer attrition: top-customer rule and exclusions

- `CR_LOST_RULE=gt_top_n` follows GT's top-customer attrition method: a customer is lost when it is at or
  below the threshold in every year to the last (as `template`); the N largest customers by base-year revenue
  are never counted lost; attrition per year is the others' lost revenue over the others' base-year revenue;
  the average is weighted by (1 - the top N's share of revenue in the last year). N is typed on the Attrition
  sheet (default `CR_TOP_N`, 10). Ties at the N-th place all count as top customers. `first_drop` stays the
  default rule until Shantanu decides.
- Exclusions (`intangibles.customer_relationships.exclusions`, reason `related_party` or `not_a_customer`) are
  set by the analyst, never by an agent. Confirmed ones are left out of the Attrition sheet and their
  order-book stub amounts are zeroed (kept aside on the row); suggested ones change nothing.
