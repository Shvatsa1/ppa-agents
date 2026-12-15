"""Agent specifications: the single source of truth for what each agent does, needs and produces.

Used by
  - ppa/agents/registry.py         reads/writes/required of the planned agents
  - ppa/orchestrator/graph.py      dependency graph and stages (derived from reads/writes)
  - ppa/tools/agent_tracker.py     the Agent Tracker workbook (one subsheet per agent + I/O mapping)
  - tests/test_specs.py            built agents must match their spec; every read has a producer

Conventions
  - `path` is a dotted path into DealState (ppa/state/models.py). Agents only write their `writes`.
  - `source` of an input: "agent:<name>" (another agent's output), "upload:<role>" (a file the analyst
    uploads with that role), "analyst" (typed answer / override), "deal" (deal set-up form).
  - Consumers of an output are NOT listed by hand: they are derived from every agent's `reads`, so the
    mapping sheet cannot drift from the code.
  - Workbook tab names are GT's master-sheet tabs (see local/reference for the private reading notes).
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class In:
    what: str                       # data item in plain words
    source: str                     # agent:<name> | upload:<role> | analyst | deal
    path: str | None = None         # DealState path read (None for raw file contents)
    fmt: str = ""                   # format / structure expected
    required: bool = False          # agent is blocked without it
    note: str = ""


@dataclass(frozen=True)
class Out:
    what: str
    path: str                       # DealState path written
    fmt: str = ""                   # structure / data type
    tab: str = ""                   # GT workbook tab + area it lands in ("" = state only)


@dataclass(frozen=True)
class Check:
    check: str
    on_fail: str                    # what the agent does
    blocking: bool = False          # raises a blocking question


@dataclass(frozen=True)
class AgentSpec:
    name: str
    title: str
    phase: int                      # 1 = built for the demo; 2, 3 = later milestones (CLAUDE.md s.14)
    reads: list[str]
    writes: list[str]
    required: list[str]
    purpose: str
    responsibilities: list[str]
    tasks: list[str]                # ordered steps
    outcome: str
    inputs: list[In]
    outputs: list[Out]
    checks: list[Check]
    tools: list[str]
    model: str
    tabs: list[str]                 # GT workbook tabs this agent fills
    human_in_loop: list[str] = field(default_factory=list)
    open_points: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------------------------- specs
SPECS: list[AgentSpec] = [
    AgentSpec(
        name="data_entry", title="Data Entry", phase=1,
        reads=["files", "deal.base_unit"], writes=["financials", "mapping_log", "supporting"], required=["files"],
        purpose="Turn whatever the client sent into GT's FSA P&L and FSA BS (historicals + projections), "
                "reconciled, and locate the supporting schedules other agents need.",
        responsibilities=[
            "Find every financial table in Excel, CSV and PDF files, whatever the layout (years across or down, "
            "hidden sheets, merged headers).",
            "Detect units (lakh, crore, '000, million) and convert everything to the deal's base unit.",
            "Map each client line item to a GT FSA line item, with method, confidence and reasoning.",
            "Merge historicals and projections from several files; resolve or flag conflicts.",
            "Reconcile: client arithmetic, rebuilt subtotals vs client totals, balance sheet balances, period "
            "continuity.",
            "Inventory the supporting schedules (customer list, order book, headcount, fixed asset register) "
            "so Identification, Fair Value and MPEEM know where they are.",
            "Ask the analyst about every low-confidence mapping, unknown unit and failed check.",
        ],
        tasks=[
            "Profile each file and sheet (used range, periods, unit hints, hidden sheets).",
            "Classify sheets: pnl, bs, cashflow, projections, customer_list, order_book, headcount, "
            "fixed_asset_register, notes, other.",
            "Extract tables: header row, period axis, label column, subtotal rows.",
            "Resolve units per table (caption, else blocking question).",
            "Map rows: client memory > synonyms > fuzzy (>= 90) > one model batch per table.",
            "Normalise sign convention and unit; merge across files; drop projections where actuals exist.",
            "Run reconciliation checks; turn failures into grouped questions.",
            "Record the supporting-schedule inventory.",
        ],
        outcome="financials.historicals / projections as line item x period grids of Val (base unit, GT sign "
                "convention), every value traceable to file/sheet/cell; mapping log; check results; questions.",
        inputs=[
            In("Historical P&L and balance sheet (3-5 years)", "upload:client_data", "files",
               ".xlsx/.xls/.csv or text PDF (audited accounts, MIS)", True),
            In("Projections / business plan", "upload:client_data", "files", ".xlsx/.csv", False,
               "Without it DCF, MPEEM and RFR cannot run."),
            In("Customer list, order book, headcount, fixed asset register", "upload:client_data", "files",
               ".xlsx/.csv sheets", False, "Inventoried only; parsed by downstream agents."),
            In("Deal base unit and currency", "deal", "deal.base_unit", "e.g. INR_mn, INR", True),
            In("Client mapping memory", "analyst", None, "data/clients/<client>/mappings.yaml", False,
               "Answers from earlier deals reused first."),
            In("GT FSA line-item catalogue and synonyms", "analyst", None,
               "config/fsa_line_items.yaml, config/synonyms.yaml (+ local/ overrides)", True),
        ],
        outputs=[
            Out("Historical FSA P&L and BS", "financials.historicals",
                "{fsa_id: {period 'FY24A': Val[float]}}", "FSA PL / FSA BS - actual columns"),
            Out("Projected FSA P&L and BS", "financials.projections",
                "{fsa_id: {period 'FY26E': Val[float]}}", "FSA PL / FSA BS - projection columns"),
            Out("Periods and unit", "financials.periods_actual",
                "list[str]; also periods_estimate, unit", "FSA PL / FSA BS header rows"),
            Out("Reconciliation results", "financials.checks", "list[CheckResult]", "Checks sheet"),
            Out("Mapping decisions", "mapping_log",
                "list[MappingDecision]: source ref, label, fsa_id, method, confidence, reasoning", "Mapping sheet"),
            Out("Supporting schedule inventory", "supporting",
                "{customer_list|order_book|headcount|fixed_asset_register: [{file, sheet, used_range, periods}], "
                "missing: [...]}"),
        ],
        checks=[
            Check("No financial table found in any upload", "Blocking question: which file holds the P&L/BS?", True),
            Check("Unit of a table unknown", "Blocking question with unit options; values held back", True),
            Check("Balance sheet does not balance (any period)", "Blocking question listing the periods", True),
            Check("Rebuilt subtotal differs from client's own total", "Question naming the inner line items "
                  "that explain it (planted-error case)"),
            Check("Client's own arithmetic does not add up", "Question; value kept as reported"),
            Check("Same line/period differs between files", "Question with both values; first file used"),
            Check("Gap between last actual and first projection year", "Question"),
            Check("Low-confidence or unmapped material line", "Question with FSA options; answer saved to "
                  "client mapping memory"),
            Check("Sheet classification low confidence", "Analyst can override in the Files panel"),
            Check("Note to accounts does not add up to its face line", "Question; face amount kept for that "
                  "year, note lines used for the years that add up"),
        ],
        tools=["profiler (units, periods, hidden sheets)", "classifier", "table extractor (Excel + PDF)",
               "synonym/fuzzy mapper (rapidfuzz)", "unit converter", "reconciler", "client mapping memory"],
        model="Rules first; Sonnet only for rows rules cannot place (one call per table).",
        tabs=["FSA PL", "FSA BS"],
        human_in_loop=["Confirm low-confidence mappings", "Confirm units when no caption"],
    ),
    AgentSpec(
        name="customer_relationships", title="Customer Attrition & Relationships", phase=2,
        reads=["files", "financials", "supporting", "deal.base_unit", "deal.valuation_date", "consideration"],
        writes=["intangibles.customer_relationships"], required=["financials"],
        purpose="Turn the client's customer-wise revenue file (any layout) into GT's Attrition sheet, with "
                "duplicate names merged, so the CR sheet values customer relationships by GT's formulas.",
        responsibilities=[
            "Read customer revenue in any layout (years across, long monthly, one sheet per year); drop total "
            "and blank rows; keep credit notes as their own rows.",
            "Detect the unit from the caption, else from the ratio to FSA revenue; convert to the base unit.",
            "Merge duplicate customer names: exact after normalising automatically; every other merge only "
            "after the consultant confirms; group companies and other countries never merged.",
            "Tie the customer total to FSA total revenue per year (9% tolerance).",
            "Size the Attrition sheet to customers x years (years - 1 attrition, new and existing columns) "
            "and fill its input cells; the template's formulas compute attrition, renewal probability, "
            "new-customer share and existing-customer growth.",
        ],
        tasks=[
            "Save each customer file byte for byte with a sidecar before parsing.",
            "Read the layout by rules; one model call (mapping) only when no customer or year column is found.",
            "Normalise names; score close pairs (name similarity, revenue handover, identifiers); one batched "
            "model call (judgement) for the middle band; a model 'same' is only a suggestion.",
            "Recompute lost, new and existing revenue in Python for checks and questions only.",
            "Tie-out; questions; state with provenance. The runner writes model.xlsx after the run.",
        ],
        outcome="intangibles.customer_relationships: customer table with provenance, merge map, base year, "
                "lost / new / existing revenue and rates (checks only), tie-out, checks; model.xlsx with "
                "Attrition filled and Inputs_v2 C143 set.",
        inputs=[
            In("Customer-wise revenue", "upload:customer_list", "files", ".xlsx/.xls/.csv", False,
               "A customer sheet inside a client_data file, classified by Data Entry, is read too."),
            In("FSA total revenue by year", "agent:data_entry", "financials", "FSA P&L row 15", True),
            In("Location of the customer list", "agent:data_entry", "supporting", "{customer_list}", False),
            In("Base unit", "deal", "deal.base_unit", "unit code", False),
            In("Valuation date", "deal", "deal.valuation_date", "ISO date", False),
            In("SPA closing date", "agent:spa_reader", "consideration", "ISO date", False),
            In("Merge confirmations, threshold, attrition override, SG&A share", "analyst", None,
               "answers; Inputs_v2 C144, C145, C148", False),
        ],
        outputs=[
            Out("Clean customer table, merge map, attrition, new share, growth, tie-out",
                "intangibles.customer_relationships",
                "{customers, merge_map, base_year, years, lost, new, existing, rates, checks}",
                "Attrition, Inputs_v2 C143"),
        ],
        checks=[
            Check("No customer revenue file", "Blocking question asking for it", True),
            Check("No FSA total revenue", "Blocking question pointing to Data Entry", True),
            Check("Only one year of customer data", "Blocking question: more years or a rate", True),
            Check("Customer total more than 9% from FSA revenue in a year", "Blocking question listing the "
                  "years and the customers with the largest change", True),
            Check("Model call failed (layout or name pairs)", "Blocking question; pairs raised to the "
                  "consultant", True),
            Check("No unit caption and no unit within 15% of FSA revenue", "Question with unit options"),
            Check("Merging changes total revenue; a customer lost twice; lost above base revenue",
                  "Check fails; recorded"),
        ],
        tools=["customer revenue reader", "unit detection and conversion", "name normaliser and pair scorer "
               "(difflib)", "per-client merge map", "Attrition resizer and writer", "attrition statistics "
               "(check only)"],
        model="Rules first; mapping role only for unreadable layouts; judgement role for ambiguous name pairs.",
        tabs=["Attrition", "Inputs_v2 (C143)"],
        human_in_loop=["Confirm every non-exact merge", "Tie-out above 9%", "Attrition threshold and override",
                       "SG&A share"],
        open_points=["GT's lost-customer rule (setting CR_LOST_RULE)", "Order book moves to a Customer "
                     "Contracts agent", "Vishal's further step (placeholder)"],
    ),
    AgentSpec(
        name="spa_reader", title="SPA Reader", phase=1,
        reads=["files", "deal.base_unit"],
        writes=["consideration", "deal.valuation_date", "deal.target", "deal.acquirer", "deal.sellers",
                "deal.pct_acquired", "deal.deal_structure", "deal.prefilled"], required=["files"],
        purpose="Extract the consideration and key deal terms from the SPA and deal documents, every item "
                "with clause, page and a verified quote.",
        responsibilities=[
            "Parties, signing and closing dates, % acquired, price mechanism.",
            "Every consideration component: cash at close, deferred, earn-out, shares, seller note, escrow/"
            "holdback - with amount as written, timing, stated payment date and conditions.",
            "Price adjustments (net debt, working capital, cash, leakage) and non-compete covenants.",
            "Read funds-flow and closing statements (role deal_doc) for payment amounts and dates.",
            "Sum the price excluding contingent consideration in Python; never add the earn-out or a "
            "carved-out escrow.",
            "Suggest the valuation date (= closing date) unless the analyst has set one.",
            "Deal structure (share purchase, subscription, business transfer, asset purchase, merger), price "
            "currency, earn-out terms (metric, periods, thresholds, formula, cap, dates), working-capital peg, "
            "transaction costs, share consideration, settlement of pre-existing relationships, specific "
            "indemnities and governing law, each with a verified quote.",
            "Fill the deal set-up (target, acquirer, sellers, % acquired, structure) where the analyst left it "
            "empty; never overwrite an analyst value.",
        ],
        tasks=[
            "Split SPA (PDF, Word or HTML) into clause/page passages, long clauses cut into parts; short docs "
            "are read whole, long ones by keyword search with every topic (price, earn-out, closing, "
            "adjustments, structure, covenants, indemnities, law) guaranteed a place in the excerpt.",
            "Append relevant passages from deal documents.",
            "One model call returning SpaExtraction (amounts as text, quotes, clause refs).",
            "Verify each quote verbatim against the documents; unverified = low confidence.",
            "Parse amounts and convert to base unit in Python; compute total excluding contingent.",
            "Raise questions (earn-out FV, deferred PV, adjustments, missing items).",
        ],
        outcome="consideration: components with Val amounts + sources, total excl. contingent, earn-out "
                "maximum (face value, flagged), dates, adjustments, covenants; suggested valuation date.",
        inputs=[
            In("Share purchase agreement", "upload:spa", "files", "Text PDF, .docx or .htm/.html", True),
            In("Funds flow / closing statement / disclosure letter", "upload:deal_doc", "files",
               "Text PDF, .docx or .htm/.html", False),
            In("Deal base unit and currency", "deal", "deal.base_unit", "", True),
        ],
        outputs=[
            Out("Consideration components", "consideration.items",
                "list[ConsiderationItem]: type, amount Val, timing, due_date Val, conditions, needs_fair_value",
                "Consideration - component, amount, payment date"),
            Out("Total excl. contingent (Python sum)", "consideration.total_excl_contingent", "Val[float]",
                "Consideration"),
            Out("Earn-out maximum (face value)", "consideration.contingent_max", "Val[float]", "Earnout inputs"),
            Out("Dates, parties, % acquired", "consideration.closing_date",
                "Val[str] ISO dates; parties dict; pct_acquired Val", "Inputs header"),
            Out("Price adjustments", "consideration.adjustments", "list[{kind, description, source}]",
                "Reco for excess"),
            Out("Non-compete covenants", "consideration.non_compete", "{covenants: [{who, duration, scope}]}"),
            Out("Suggested valuation date", "deal.valuation_date", "ISO date", "Inputs - valuation date"),
            Out("Deal structure and price currency", "consideration.deal_structure",
                "Val[str] (+ consideration.currency Val[str] ISO code)", "Inputs header"),
            Out("Earn-out terms", "consideration.earn_out_terms",
                "list[{metric, periods, thresholds_text, payout_formula_text, cap_text, payment_dates_text, "
                "verified, source}]", "Earnout inputs"),
            Out("Working-capital peg, transaction costs, share consideration", "consideration.working_capital_peg",
                "{text, verified, source}; transaction_costs / share_consideration lists", "Reco for excess"),
            Out("Pre-existing relationships, specific indemnities, governing law",
                "consideration.specific_indemnities",
                "lists of {description|matter, amount_text, verified, source}; governing_law Val[str]",
                "Query (SPA section)"),
            Out("Deal set-up from the SPA", "deal.target",
                "target, acquirer, sellers, pct_acquired, deal_structure; deal.prefilled records what the agent "
                "filled", "Inputs header"),
        ],
        checks=[
            Check("SPA has no machine-readable text", "OCR if installed; else blocking question: upload text PDF/Word", True),
            Check("No purchase price found", "Blocking question: which clause sets the price?", True),
            Check("Quote not found verbatim", "Confidence low; note listing the quotes"),
            Check("Amount not in the document as written", "Confidence medium"),
            Check("Amount unreadable", "Question asking for the amount"),
            Check("Earn-out present", "Question + needs_fair_value=True -> Consideration FV agent"),
            Check("Deferred consideration present", "Question: discount to PV?"),
            Check("Completion adjustments present", "Question: final adjustment agreed?"),
            Check("No closing date stated", "Question for the valuation date"),
            Check("SPA currency differs from deal currency", "Question: which currency to use"),
            Check("Analyst already set a deal field", "Field left as entered; SPA value kept in consideration"),
            Check("Deal document conflicts with SPA", "Model reports it in open points -> question; SPA wins"),
            Check("Model call blocked by policy", "Blocking question to enter terms manually; never retried", True),
        ],
        tools=["clause/page splitter (pdfplumber, python-docx, stdlib HTML parser)", "keyword section search", "verbatim quote "
               "locator", "amount parser + unit converter"],
        model="Opus (judgement): one call per run.",
        tabs=["Consideration", "Fund Flow_Final", "Reco for excess", "Inputs (header)", "Query (SPA section)"],
        human_in_loop=["Earn-out treatment", "Deferred PV yes/no", "Final completion adjustment"],
    ),
    AgentSpec(
        name="contributory_assets", title="Contributory Asset Charges", phase=2,
        reads=["files", "supporting", "financials", "deal.base_unit", "deal.currency", "deal.valuation_date", "consideration"],
        writes=["intangibles.workforce", "intangibles.contributory_assets"], required=["financials"],
        purpose="Workforce cost by grade, and the contributory asset charges the customer-relationship "
                "calculation uses. An empty grade is reported; the template formulas are not changed.",
        responsibilities=[
            "Headcount, fully loaded cost and time to productivity, by the grades the template already has.",
            "Contributory charges for working capital, fixed assets, workforce and brand.",
            "Write only this agent's cells. Do not change the template's grade formulas.",
        ],
        tasks=["Read headcount and financials.", "Write Appendix 2 and Inputs_v2 C95:C110.",
               "Report a grade the template cannot divide."],
        outcome="intangibles.workforce and intangibles.contributory_assets, with sources.",
        inputs=[
            In("Headcount, payroll, tax report", "upload:headcount", "files", "Excel or PDF", False),
            In("Supporting schedules", "agent:data_entry", "supporting", "inventory", False),
            In("Financials", "agent:data_entry", "financials", "FSA grids", True),
            In("Base unit", "deal", "deal.base_unit", "", False),
            In("Currency", "deal", "deal.currency", "", False),
            In("Valuation date", "deal", "deal.valuation_date", "ISO date", False),
            In("SPA closing date", "agent:spa_reader", "consideration", "ISO date", False),
        ],
        outputs=[
            Out("Assembled workforce", "intangibles.workforce", "grades and value", "Appendix 2"),
            Out("Contributory asset charges", "intangibles.contributory_assets", "charges", "Contributory Assets"),
        ],
        checks=[Check("A grade the template divides by is empty or zero", "Reported; formula left as it is", True)],
        tools=["template writer"],
        model="None for numbers.",
        tabs=["Appendix 2", "Inputs_v2"],
        human_in_loop=["Grade costs"],
    ),
    AgentSpec(
        name="customer_contracts", title="Customer Contracts", phase=2,
        reads=["files", "supporting", "financials", "intangibles.customer_relationships",
               "deal.valuation_date", "deal.base_unit", "deal.currency", "deal.fiscal_year_end", "consideration"],
        writes=["intangibles.customer_contracts"],
        required=["financials", "deal.fiscal_year_end"],
        purpose="Order-book revenue and the remaining term of signed customer contracts.",
        responsibilities=[
            "Read the order book and signed statements of work.",
            "Write the order-book total and the contract rows. B32 is thousands of the deal currency.",
            "Fiscal year-end comes from the deal. There is no default.",
        ],
        tasks=["Read the order book.", "Write Order book details.", "Leave the template formulas."],
        outcome="intangibles.customer_contracts: order-book total and contract rows.",
        inputs=[
            In("Order book", "upload:order_book", "files", "Excel", False),
            In("Supporting schedules", "agent:data_entry", "supporting", "inventory", False),
            In("Financials", "agent:data_entry", "financials", "FSA grids", True),
            In("Customer relationships", "agent:customer_relationships", "intangibles.customer_relationships",
               "", False),
            In("Valuation date", "deal or derived from statements", "deal.valuation_date", "ISO date", False),
            In("SPA closing date", "agent:spa_reader", "consideration", "ISO date", False),
            In("Base unit", "deal", "deal.base_unit", "", False),
            In("Currency", "deal", "deal.currency", "", False),
            In("Fiscal year-end", "deal", "deal.fiscal_year_end", "MM-DD", True),
        ],
        outputs=[
            Out("Customer contracts", "intangibles.customer_contracts", "order book and rows",
                "Order book details"),
        ],
        checks=[Check("No order book", "Question; the block stays blank", True),
                Check("Fiscal year-end missing", "Blocking question on the deal", True)],
        tools=["order-book reader"],
        model="Mapping role only, for an unreadable layout.",
        tabs=["Order book details"],
        human_in_loop=["Contract rows"],
    ),
    AgentSpec(
        name="comparables", title="Comparables", phase=2,
        reads=["files", "deal.valuation_date", "deal.currency", "financials", "supporting", "consideration"],
        writes=["comparables"], required=["financials"],
        purpose="Build the peer set from the analyst's Capital IQ / Bloomberg export and compute unlevered betas.",
        responsibilities=[
            "Parse the peer export tolerating column-name variants.",
            "Propose inclusion/exclusion of each peer with a reason.",
            "Unlever each beta (Hamada) in tested Python; report median/mean beta and D/E.",
        ],
        tasks=["Detect the export layout and columns (levered beta, D/E or debt + market cap, tax rate, "
               "country, industry).",
               "Model reviews business descriptions -> include/exclude with reasons (suggested).",
               "Python: betaU = betaL / (1 + (1 - t) x D/E); median, mean, quartiles.",
               "Questions for missing columns, stale exports and borderline peers."],
        outcome="comparables: peer table with include flags and reasons, unlevered betas, summary statistics.",
        inputs=[
            In("Peer export (Capital IQ / Bloomberg)", "upload:market_data", "files",
               ".xlsx/.csv with beta, debt, market cap, tax", False),
            In("Valuation date", "deal or derived from statements", "deal.valuation_date", "ISO date", False),
            In("Financials", "agent:data_entry", "financials", "FSA grids", True),
            In("Supporting schedules", "agent:data_entry", "supporting", "inventory", False),
            In("SPA closing date", "agent:spa_reader", "consideration", "ISO date", False),
            In("Deal currency", "deal", "deal.currency", "", False, "For currency mismatches in the export."),
            In("Target business description", "upload:client_data", "files", "Any", False,
               "For relevance of peers."),
        ],
        outputs=[
            Out("Peer table", "comparables.peers",
                "list[{name, country, betaL, D/E, tax, betaU, include, reason}]", "CIQ"),
            Out("Summary statistics", "comparables.summary", "{median_betaU, mean_betaU, median_DE, n}",
                "WACC_US - beta, D/E"),
        ],
        checks=[Check("No peer export uploaded", "Agent blocked; question asking for the export", True),
                Check("Required column missing (beta, D/E)", "Question naming the column"),
                Check("Fewer than 5 included peers", "Warning question"),
                Check("Negative or > 3 beta, D/E > 200%", "Peer flagged; excluded by default with reason")],
        tools=["column-variant parser", "Hamada unlever/relever (unit-tested)", "statistics"],
        model="Sonnet for include/exclude reasons; all numbers in Python.",
        tabs=["CIQ"],
        human_in_loop=["Confirm peer set"],
    ),
    AgentSpec(
        name="identification", title="Identification", phase=1,
        reads=["financials", "supporting", "consideration", "files"], writes=["identification"],
        required=["financials"],
        purpose="Propose which intangible assets exist and how each is valued.",
        responsibilities=[
            "For customer relationships, order backlog, trade name, technology/software, non-compete: "
            "recommend or not, with rationale.",
            "Pick the method (MPEEM, relief from royalty, with-and-without, cost) and an indicative useful life.",
            "Enforce one primary MPEEM asset; backlog may be secondary MPEEM with a short life.",
            "List the data each asset needs and ask for what is missing.",
        ],
        tasks=["Read business description, revenue profile, supporting-schedule inventory, SPA covenants.",
               "Model proposes the asset list with reasoning and sources.",
               "Python enforces method rules (single primary MPEEM, non-compete only if a covenant exists).",
               "Questions for missing customer list / order book / brand evidence."],
        outcome="identification.assets: one entry per candidate asset with flag, method, life range, rationale, "
                "data needed.",
        inputs=[
            In("Revenue and margin profile", "agent:data_entry", "financials", "FSA grids", True),
            In("Customer list / order book presence", "agent:data_entry", "supporting", "inventory", False),
            In("Non-compete covenants and earn-out terms", "agent:spa_reader", "consideration",
               "consideration.non_compete", False),
            In("Business description, IM, website extract", "upload:client_data", "files", "Any", False),
        ],
        outputs=[
            Out("Candidate intangibles", "identification.assets",
                "list[{asset, recommend, method, life_years_range, rationale, sources, data_needed, status}]",
                "Inputs - exhibit index (which asset tabs apply)"),
            Out("Primary MPEEM asset", "identification.primary_mpeem", "asset id"),
        ],
        checks=[Check("No business description available", "Question (blocking for recommendations)", True),
                Check("More than one primary MPEEM asset proposed", "Python keeps the highest-revenue one, "
                      "flags the rest"),
                Check("Non-compete proposed without an SPA covenant", "Downgraded to not recommended"),
                Check("Judgement without reasoning or sources", "Downgraded to suggested")],
        tools=["supporting-schedule inventory", "SPA covenant lookup", "method rule checker"],
        model="Opus (judgement).",
        tabs=["Inputs (exhibit index)"],
        human_in_loop=["Confirm asset list and lives"],
    ),
    AgentSpec(
        name="wacc", title="WACC", phase=2,
        reads=["files", "deal.valuation_date", "deal.currency", "financials", "consideration",
               "intangibles.customer_relationships", "supporting", "comparables"],
        writes=["wacc"], required=["financials"],
        purpose="Assemble cost of equity and cost of debt inputs; the template computes WACC.",
        responsibilities=[
            "Relever the median unlevered beta at the target capital structure.",
            "Take Rf, ERP, size premium, country risk and inflation risk premia from uploaded sources dated "
            "near the valuation date - never invented.",
            "Weight country/inflation premia by revenue geography.",
            "Suggest CSRP with reasoning (analyst confirms).",
            "Derive the per-asset discount-rate table (WACC + premium; NWC/fixed asset blended Kd/Ke).",
        ],
        tasks=["Read comparables summary.", "Parse Rf/ERP/size/CRP/IRP tables (market_data).",
               "Python: relever beta, Ke = Rf + beta x ERP + premia; post-tax Kd; weights.",
               "Write inputs; read back template WACC after recalc."],
        outcome="wacc: every CAPM input with source and date, target D/E, Kd, CSRP (suggested), computed "
                "Ke/WACC (Python check vs template), per-asset discount rates.",
        inputs=[
            In("Unlevered beta, D/E", "agent:comparables", "comparables", "summary", False),
            In("Rf, ERP, size premium, CRP, IRP tables", "upload:market_data", "files", ".xlsx/.csv/.pdf", False),
            In("Valuation date", "agent:spa_reader", "deal.valuation_date", "ISO date", False,
               "Analyst override wins."),
            In("Revenue split by geography; tax rate", "agent:data_entry", "financials", "FSA grids", True,
               "Geography split usually a question."),
            In("Customer relationships", "agent:customer_relationships", "intangibles.customer_relationships",
               "", False),
            In("Supporting schedules", "agent:data_entry", "supporting", "inventory", False),
            In("SPA closing date", "agent:spa_reader", "consideration", "ISO date", False),
            In("Deal currency", "deal", "deal.currency", "e.g. INR", False,
               "Rf, ERP and CRP must be in the same currency as the cash flows."),
            In("CSRP, premiums over WACC per asset class", "analyst", None, "%", True),
        ],
        outputs=[
            Out("CAPM inputs", "wacc.inputs", "{rf, erp, beta_relevered, size, crp, irp, csrp: Val}",
                "WACC_US, Rfr_US, ERP, Size Premium, CRP, IRP"),
            Out("Capital structure and Kd", "wacc.capital_structure", "{de, kd_pre_tax, tax_rate: Val}", "WACC_US"),
            Out("WACC / Ke (Python cross-check + template read-back)", "wacc.result", "{ke, kd_post_tax, wacc}",
                "Inputs - rate table"),
            Out("Per-asset discount rates", "wacc.asset_rates", "{nwc, fixed_assets, workforce, brand, cr, cc}",
                "Inputs - rate table"),
        ],
        checks=[Check("Market data source missing or undated", "Blocking question; placeholder in template", True),
                Check("Source dated > 3 months from valuation date", "Question"),
                Check("Python WACC differs from template WACC", "Check fails; flagged in Checks sheet"),
                Check("WACC outside 8-25% (INR) sanity band", "Warning question")],
        tools=["market-data table parser", "beta relever", "CAPM calculator (unit-tested)"],
        model="None for numbers; Opus only to suggest CSRP with reasoning.",
        tabs=["WACC_US", "Rfr_US", "ERP", "Size Premium", "CRP", "IRP", "Inputs (rate table)"],
        human_in_loop=["CSRP", "Premiums over WACC", "Revenue geography"],
    ),
    AgentSpec(
        name="fair_value", title="Fair Value", phase=2,
        reads=["financials", "supporting", "files", "deal.valuation_date"], writes=["fair_value"],
        required=["financials"],
        purpose="Restate the closing balance sheet to fair value (tangible net assets).",
        responsibilities=[
            "Take the balance sheet at the valuation date (or nearest) from the FSA BS.",
            "Default book value = fair value for working capital unless evidence says otherwise.",
            "Propose step-ups from the fixed asset register and appraisal reports - always suggested.",
            "Identify transaction-related liabilities, debt-like items and cash.",
        ],
        tasks=["Pick the closing BS column.", "Read FAR / appraisal if present.",
               "Model proposes step-ups with reasoning; Python totals net tangible assets."],
        outcome="fair_value: line-by-line book value, adjustment, fair value (Val each), net tangible assets.",
        inputs=[
            In("Closing balance sheet", "agent:data_entry", "financials", "FSA BS grid", True),
            In("Fixed asset register location", "agent:data_entry", "supporting", "inventory", False),
            In("Appraisal / valuation reports", "upload:client_data", "files", "PDF", False),
            In("Valuation date", "deal or derived from statements", "deal.valuation_date", "ISO date", False),
        ],
        outputs=[
            Out("Tangible assets and liabilities at FV", "fair_value.lines",
                "list[{fsa_id, book, adjustment, fair, reasoning, status}]", "Summary - tangible block"),
            Out("Net tangible assets", "fair_value.net_tangible", "Val[float] (Python sum)", "Summary"),
        ],
        checks=[Check("No BS at or near the valuation date", "Blocking question", True),
                Check("Valuation date between BS dates", "Question: roll-forward or use nearest?"),
                Check("Step-up without evidence", "Kept as suggested, never filled")],
        tools=["FSA BS reader", "FAR parser"],
        model="Opus for step-up suggestions; totals in Python.",
        tabs=["Summary (tangible block)"],
        human_in_loop=["Confirm every step-up"],
    ),
    AgentSpec(
        name="consideration_fv", title="Earn-out & Consideration FV", phase=2,
        reads=["consideration", "deal.valuation_date", "deal.base_unit", "deal.currency", "financials",
               "comparables", "wacc", "files"],
        writes=["consideration_fv"], required=["consideration"],
        purpose="Turn the contractual consideration into purchase consideration at fair value: PV of deferred "
                "and holdback payments, and the fair value of the earn-out.",
        responsibilities=[
            "Translate each earn-out clause into a structured payoff (metric, period, thresholds, caps, "
            "payment date) with quotes.",
            "Value the earn-out: scenario-weighted or Monte Carlo simulation in Python (metric volatility, "
            "metric-specific discount rate, operating-leverage adjustment), seeded and reproducible.",
            "Discount deferred consideration and holdbacks to the valuation date.",
            "Produce total purchase consideration at fair value for DCF (IRR) and Assembly (goodwill).",
        ],
        tasks=["Read consideration items flagged needs_fair_value and those with future payment dates.",
               "Model structures the payoff; Python validates against the quoted clause.",
               "Python: revenue/EBITDA discount rates from WACC/Ke and operating leverage; simulation.",
               "Python: PV factor per payment = (1 + rate)^-t from valuation date; probability x amount x PV."],
        outcome="consideration_fv: per component amount, payment date, probability, PV factor, PV; earn-out FV "
                "with simulation settings; total consideration at fair value.",
        inputs=[
            In("Consideration components, payment dates, earn-out terms", "agent:spa_reader", "consideration",
               "items, contingent_max, adjustments", True),
            In("Valuation date", "deal or derived from statements", "deal.valuation_date", "ISO date", False),
            In("Base unit", "deal", "deal.base_unit", "", False),
            In("Currency", "deal", "deal.currency", "", False),
            In("Projected revenue / EBITDA (earn-out metric)", "agent:data_entry", "financials",
               "projection grids", False, "Management case for the earn-out years."),
            In("Ke, Kd, WACC", "agent:wacc", "wacc", "result", False, "Discount rates for payments and metrics."),
            In("Peer set", "agent:comparables", "comparables", "summary", False),
            In("Management earn-out scenarios / probabilities", "upload:client_data", "files", ".xlsx", False),
            In("Metric volatility, payment risk rate", "analyst", None, "%", False),
        ],
        outputs=[
            Out("Per-component PV schedule", "consideration_fv.items",
                "list[{type, amount, payment_date, probability, pv_factor, pv: Val}]", "Consideration"),
            Out("Earn-out fair value + settings", "consideration_fv.earnout",
                "{fair_value Val, method, iterations, seed, metric_rates, volatility}",
                "Earnout, Revenue Disc Rate, EBITDA Dis Rate, Operational Leverage"),
            Out("Total consideration at fair value", "consideration_fv.total", "Val[float] (Python sum)",
                "Consideration total -> Summary"),
        ],
        checks=[Check("Earn-out payoff cannot be structured from the clause", "Blocking question; earn-out "
                      "FV left pending", True),
                Check("Payment date missing", "Question; timing from SPA text used as suggested"),
                Check("Earn-out FV > contractual maximum or < 0", "Error; result rejected"),
                Check("Analyst treats earn-out as compensation", "Excluded from consideration; noted"),
                Check("Simulation not converged (std error > 1% of FV)", "Re-run with more iterations")],
        tools=["payoff structurer", "Monte Carlo engine (numpy-free, seeded)", "PV factor helper",
               "operating-leverage calculator"],
        model="Opus to structure the payoff from the clause; all valuation in Python.",
        tabs=["Consideration", "Earnout", "Revenue Disc Rate", "EBITDA Dis Rate", "Operational Leverage"],
        human_in_loop=["Earn-out treatment", "Volatility and probabilities"],
    ),
    AgentSpec(
        name="dcf", title="DCF / BEV", phase=2,
        reads=["financials", "files", "deal.valuation_date", "deal.base_unit", "consideration",
               "consideration_fv", "comparables", "wacc"], writes=["dcf"],
        required=["financials"],
        purpose="Business enterprise value from the projections, and the IRR implied by the price.",
        responsibilities=[
            "Write projection drivers: revenue, EBITDA, D&A, capex, change in NWC, tax (with loss carry-forward), "
            "deal-specific adjustments.",
            "Stub period and mid-year convention from the valuation date and fiscal year end.",
            "Terminal value (Gordon growth); bridge to equity (+ cash, FDs, DTA - transaction liabilities).",
            "Solve the IRR that equates DCF value to consideration at fair value (Python solver, not goal-seek).",
            "Explain the IRR - WACC gap in plain English.",
        ],
        tasks=["Write inputs to DCF tab.", "Recalculate; read back BEV.", "Solve IRR in Python; write it.",
               "Compare IRR with WACC."],
        outcome="dcf: BEV, equity value, IRR, IRR-WACC gap with explanation; EBIT margin and revenue path for "
                "MPEEM/RFR.",
        inputs=[
            In("Projections and closing BS (cash, DTA, NWC, capex)", "agent:data_entry", "financials",
               "FSA grids", True),
            In("WACC", "agent:wacc", "wacc", "result", False),
            In("Total consideration at fair value", "agent:consideration_fv", "consideration_fv",
               "total", False, "Needed for IRR only; BEV runs without it."),
            In("Contractual consideration", "agent:spa_reader", "consideration", "items", False),
            In("Peer set", "agent:comparables", "comparables", "summary", False),
            In("Valuation date", "deal or derived from statements", "deal.valuation_date", "ISO date", False),
            In("Base unit", "deal", "deal.base_unit", "", False),
            In("Business description and other uploads", "upload:client_data", "files", "Any", False),
            In("Terminal growth, tax rate, deal-specific adjustments", "analyst", None, "%", True),
        ],
        outputs=[
            Out("BEV and equity value", "dcf.bev", "Val[float] read back from template", "DCF"),
            Out("IRR and IRR-WACC gap", "dcf.irr", "Val[float] (Python solver) + explanation", "DCF, Inputs"),
            Out("Projection path for intangibles", "dcf.projection",
                "{revenue, ebit_margin, tax_rate per period}", "DCF -> CR, CC, Brand"),
        ],
        checks=[Check("No projections", "Blocking question", True),
                Check("Terminal growth >= WACC", "Error", True),
                Check("IRR not solvable (no sign change)", "Question; IRR pending"),
                Check("|IRR - WACC| > 2%", "Question with explanation (price paid vs plan)"),
                Check("Consideration FV pending", "IRR left pending; BEV still reported")],
        tools=["template writer", "recalc backend", "IRR solver (bisection, unit-tested)"],
        model="None for numbers; Sonnet for the plain-English gap explanation.",
        tabs=["DCF"],
        human_in_loop=["Terminal growth", "Deal-specific adjustments"],
    ),
    AgentSpec(
        name="rfr", title="Relief-from-Royalty", phase=3,
        reads=["identification", "dcf", "wacc", "files"], writes=["intangibles.rfr"],
        required=["identification", "dcf", "wacc"],
        purpose="Value trade name and technology by relief from royalty. Runs BEFORE MPEEM because the brand "
                "royalty is a contributory asset charge in customer relationships.",
        responsibilities=[
            "Royalty rate from an analyst-provided benchmark (suggest a range with reasoning, never invent).",
            "Useful life, obsolescence, asset discount rate, TAB.",
            "Publish the post-tax royalty rate for MPEEM's contributory asset charge.",
        ],
        tasks=["Revenue path from DCF.", "Royalty x revenue -> tax -> PV (mid-period) + TAB.",
               "Write inputs to Brand tab; read back value."],
        outcome="intangibles.rfr: per asset royalty, life, rate, TAB, value; brand post-tax royalty for CAC.",
        inputs=[
            In("Assets to value by RFR, lives", "agent:identification", "identification", "assets", True),
            In("Revenue path, tax rate", "agent:dcf", "dcf", "projection", True),
            In("Asset discount rate", "agent:wacc", "wacc", "asset_rates", True),
            In("Royalty benchmark (RoyaltySource / ktMINE export)", "upload:market_data", "files", ".xlsx/.pdf",
               False, "Missing -> question; agent may only suggest."),
        ],
        outputs=[
            Out("RFR asset values", "intangibles.rfr.assets",
                "list[{asset, royalty_rate, life, discount_rate, tab, value: Val}]", "Brand (+ Software)"),
            Out("Brand post-tax royalty for CAC", "intangibles.rfr.brand_cac_rate", "Val[float]",
                "Contributory Assets - brand row"),
        ],
        checks=[Check("No royalty benchmark", "Blocking question; royalty suggested only", True),
                Check("Royalty > 25% of EBIT margin (profit split)", "Warning question"),
                Check("Life beyond projection horizon", "Extend with terminal growth; noted")],
        tools=["PV / TAB helpers (unit-tested)", "template writer"],
        model="Opus to suggest a royalty range with reasoning; numbers in Python/template.",
        tabs=["Brand", "Software (if identified)"],
        human_in_loop=["Royalty rate", "Useful life"],
    ),
    AgentSpec(
        name="mpeem", title="MPEEM Intangibles", phase=3,
        reads=["identification", "dcf", "wacc", "financials", "supporting", "intangibles.rfr",
               "intangibles.customer_relationships"],
        writes=["intangibles.mpeem"],
        required=["identification", "dcf", "wacc", "financials"],
        purpose="Value customer relationships and order backlog by multi-period excess earnings. Workforce "
                "and contributory asset charges are written by the contributory-assets agent.",
        responsibilities=[
            "Assembled workforce: headcount x (recruiting + training + lost productivity) per grade.",
            "Contributory asset charges: NWC and fixed assets as % of revenue x required return; workforce x "
            "return; brand at the post-tax royalty from RFR.",
            "Customer relationships valuation inputs come from the Customer Attrition & Relationships agent; "
            "CR is computed by GT's formulas.",
            "Order backlog: order-book revenue, short life, no brand charge.",
        ],
        tasks=["Parse the order book.", "Workforce value.",
               "CAC table.", "CR and CC cash flows -> template; read back values."],
        outcome="intangibles.mpeem: customer-relationship and order-backlog values and the inputs behind them.",
        inputs=[
            In("Primary MPEEM asset, backlog, lives", "agent:identification", "identification", "assets", True),
            In("Revenue path, EBIT margin, tax", "agent:dcf", "dcf", "projection", True),
            In("Asset discount rates", "agent:wacc", "wacc", "asset_rates", True),
            In("NWC and fixed assets % of revenue", "agent:data_entry", "financials", "FSA BS grids", True),
            In("Customer list, order book, headcount", "agent:data_entry", "supporting", "inventory", False),
            In("CR inputs (attrition, renewal, new-customer share, growth)", "agent:customer_relationships",
               "intangibles.customer_relationships", "rates", False),
            In("Brand post-tax royalty", "agent:rfr", "intangibles.rfr", "brand_cac_rate", False,
               "Brand CAC omitted (with note) if no trade name is valued."),
            In("Recruiting/training cost per grade", "analyst", None, "per grade", False),
        ],
        outputs=[
            Out("CR and CC values and inputs", "intangibles.mpeem",
                "{cr: {...}, cc: {...}} attrition, margin, CAC, rate, TAB, value Val", "CR, CC"),
        ],
        checks=[                Check("Brand valued but RFR not yet run", "Agent blocked until RFR is done", True),
                Check("Backlog revenue exceeds existing-customer revenue", "Error; question"),
                Check("Excess earnings negative in year 1", "Warning question (CAC too high?)"),
                Check("No headcount file", "Question; workforce CAC suggested from cost data")],
        tools=["customer churn calculator", "order-book parser", "CAC builder", "PV / TAB helpers"],
        model="None for numbers; Opus to suggest attrition when history is missing.",
        tabs=["CR", "CC"],
        human_in_loop=["Attrition", "Workforce cost assumptions"],
    ),
    AgentSpec(
        name="assembly", title="Assembly & Checks", phase=3,
        reads=["consideration_fv", "consideration", "fair_value", "intangibles", "dcf", "wacc", "identification",
               "financials"],
        writes=["assembly"], required=["consideration_fv", "fair_value", "intangibles"],
        purpose="Allocate the purchase price, compute goodwill and run the cross-agent checks.",
        responsibilities=[
            "Goodwill = consideration at FV - net tangible assets - intangibles (+ DTL where the template has it).",
            "WARA vs WACC vs IRR.",
            "Every input filled or explicitly pending; every identified asset valued.",
            "Build the Query sheet (all open questions) and the check report.",
        ],
        tasks=["Read back Summary/WARA after recalc.", "Run checks.", "Write Query sheet."],
        outcome="assembly: allocation table, goodwill, WARA, check results, open-question list.",
        inputs=[
            In("Consideration at FV", "agent:consideration_fv", "consideration_fv", "total", True),
            In("Contract terms (for Query sheet)", "agent:spa_reader", "consideration", "", False),
            In("Net tangible assets", "agent:fair_value", "fair_value", "net_tangible", True),
            In("Intangible values", "agent:mpeem", "intangibles", "mpeem + rfr", True),
            In("IRR", "agent:dcf", "dcf", "irr", False),
            In("WACC and asset rates", "agent:wacc", "wacc", "", False),
            In("Identified asset list", "agent:identification", "identification", "", False),
            In("Closing BS (for DTL)", "agent:data_entry", "financials", "", False),
        ],
        outputs=[
            Out("Allocation and goodwill", "assembly.allocation", "{consideration, net_tangible, intangibles[], "
                "dtl, goodwill}", "Summary"),
            Out("WARA reconciliation", "assembly.wara", "{wara, wacc, irr, diff}", "WARA"),
            Out("Check report", "assembly.checks", "list[CheckResult]", "Checks sheet"),
            Out("Client query list", "assembly.queries", "list[Question]", "Query"),
        ],
        checks=[Check("Goodwill <= 0 (bargain purchase)", "Blocking question: re-check inputs", True),
                Check("|WARA - IRR| > 1%", "Question"),
                Check("Allocation does not sum to consideration", "Error", True),
                Check("Identified asset with no value", "Error naming the asset"),
                Check("Pending input cells remain", "Listed in Query sheet")],
        tools=["template reader", "check runner"],
        model="None; Sonnet for the summary narrative.",
        tabs=["Summary", "WARA", "Query"],
    ),
]

# Reference data every agent sees (not owned by an agent)
SHARED_FIELDS = [
    ("deal.id / name / client", "Deal set-up form", "All agents", "Run folders, client mapping memory"),
    ("deal.base_unit, deal.currency", "Deal set-up form", "All agents", "Every amount is stored in this unit"),
    ("deal.standard", "Deal set-up form", "Identification, Assembly", "ASC805 / IFRS3 / INDAS103"),
    ("deal.valuation_date", "SPA Reader (suggested) or analyst", "WACC, Fair Value, Consideration FV, DCF",
     "Analyst value is never overwritten"),
    ("questions", "Every agent", "UI, Assembly (Query sheet)", "Answer -> override -> downstream re-run"),
    ("files", "Uploads (analyst)", "Data Entry, SPA Reader, Comparables, Identification, WACC, Fair Value, "
     "Consideration FV, RFR", "Role tag decides which agent reads a file"),
    ("config/fsa_line_items.yaml + synonyms.yaml", "GT template mapping (local/ overrides)", "Data Entry, writer",
     "GT FSA catalogue"),
    ("template_map.yaml", "GT template mapping", "Excel writer / reader", "Which state path lands in which cell"),
    ("Inputs tab rate table", "WACC (+ DCF IRR)", "Consideration FV, RFR, MPEEM, Assembly",
     "Discount rate per asset class"),
]

# Known gaps / overlaps that cannot be derived from reads/writes alone
KNOWN_GAPS = [
    ("Overlap", "SPA Reader and Consideration FV both touch the Consideration tab",
     "SPA Reader writes contract amounts/dates (consideration); Consideration FV writes probability, PV factor, "
     "PV (consideration_fv). Separate state sections, no double write."),
    ("Overlap", "Data Entry inventories supporting schedules; MPEEM/Fair Value parse them",
     "Intentional: Data Entry only records where they are; parsing happens once in the consuming agent."),
    ("Circularity", "IRR depends on consideration at FV; earn-out discount rates depend on WACC (not IRR)",
     "Broken by ordering WACC -> Consideration FV -> DCF. If GT derives earn-out rates from IRR, a second "
     "pass is needed."),
    ("Ordering", "Brand royalty is a CAC inside customer relationships",
     "RFR now runs before MPEEM (stage 5 -> 6); was parallel in the first tracker."),
    ("Gap", "Non-compete is valued with-and-without; no agent owns that method yet",
     "Identification may recommend it; value entered by analyst until an owner is agreed."),
    ("Gap", "Funds flow external links in GT's workbook",
     "SPA Reader reads funds-flow documents as text; external links in the template are not refreshed."),
    ("Gap", "FSA PL / FSA BS layout not yet seen",
     "Template map built on the GT laptop with structure_dump; until then a generated layout is used."),
    ("Duplicate risk", "Tax rate is needed by WACC, DCF, RFR, MPEEM",
     "Single source: wacc.capital_structure.tax_rate (analyst-confirmed); others read it."),
]


def spec_by_name() -> dict[str, AgentSpec]:
    return {s.name: s for s in SPECS}
