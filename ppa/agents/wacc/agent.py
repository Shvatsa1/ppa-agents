"""Cost of equity and WACC inputs.

Market rates come from the local pack. A judgement input with no consultant answer is
written as a default (source file "default") and the existing question stays open so an
answer replaces it. Questions that mean a file is missing stay as they are. None of them
block the agent.
"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.agents.wacc import billing as billing_mod
from ppa.agents.wacc import compute
from ppa.agents.wacc.readback import READBACK, evaluate
from ppa.agents.wacc.schema import BillingExtract, CsrpSuggestion
from ppa.config import CONFIG_DIR, LOCAL_DIR, deep_merge, load_yaml
from ppa.intake.doc_text import full_text, locate, pages_of
from ppa.intake.periods import parse_period
from ppa.market.pack import PackMissing
from ppa.market import rates
from ppa.state.models import Question, SourceRef, Val
from ppa.excel import cells

PROMPT = Path(__file__).with_name("prompt.md")
REVENUE_IDS = ("revenue_from_operations", "revenue_segment_2", "revenue_segment_3")
_DOC_KEYS = ("revenue", "billing", "sales", "currency", "usd", "inr", "aud", "gbp",
             "united states", "india", "australia", "united kingdom", "%")


def _date(text: str | None) -> date | None:
    try:
        return datetime.strptime((text or "")[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _src(file: str, quote: str | None = None, sheet: str | None = None) -> SourceRef:
    return SourceRef(file=file, sheet=sheet, quote=None if quote is None else str(quote)[:200])


def _val(value, unit, status, reasoning, sources=None, confidence="high") -> dict:
    return Val(value=value, unit=unit, status=status, reasoning=reasoning,
               sources=list(sources or []), confidence=confidence, set_by="wacc").model_dump()


def _q(qid, path, text, options=None) -> Question:
    return Question(id=qid, agent="wacc", field_path=path, text=text, blocking=False, options=options)


def _ask_split() -> Question:
    return _q("wacc:billing_missing", "wacc.billing",
              "What share of billing is in each currency? Shares must add to 100%, for example INR 80%, USD 20%.")


def _erp_rows() -> list[dict]:
    import yaml
    data: dict = {}
    for folder in (CONFIG_DIR, LOCAL_DIR):
        path = folder / "market" / "erp.yaml"
        if path.exists():
            data = deep_merge(data, yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    return list(data.get("rows") or [])


def _pick_erp(rows: list[dict], as_of: date) -> dict | None:
    chosen = None
    for row in rows:
        try:
            effective = datetime.strptime(str(row.get("effective_from"))[:10], "%Y-%m-%d").date()
        except (TypeError, ValueError):
            continue
        if effective <= as_of and row.get("erp_pct") is not None:
            if chosen is None or effective > chosen[0]:
                chosen = (effective, row)
    return None if chosen is None else chosen[1]


def _match_option(answer: str, options: list[float]) -> float | None:
    text = (answer or "").strip().lower()
    for opt in options:
        if text == compute.pct_label(float(opt)).lower():
            return float(opt)
    parsed = compute.parse_rate(answer)
    if parsed is None:
        return None
    for opt in options:
        if abs(parsed - float(opt)) <= 1e-9:
            return float(opt)
    return parsed


def _default_csrp(options: list[float], notes: list[str], note: str):
    """0% when nothing in the measured facts or the model reply supports another option."""
    notes.append(note)
    for opt in options:
        if abs(float(opt)) <= 1e-12:
            return float(opt), "low", "No basis for a premium above zero."
    return None, "low", ""


class WaccAgent(Agent):
    name = "wacc"
    title = "WACC"
    phase = 2
    built = True
    reads = ["files", "deal.valuation_date", "deal.currency", "financials", "consideration",
             "intangibles.customer_relationships", "supporting", "comparables"]
    writes = ["wacc"]
    required = []

    def run(self, state, ctx: RunContext) -> AgentResult:
        from ppa.state.dates import effective_valuation_date
        date_text, provisional = effective_valuation_date(state)
        as_of = _date(date_text)
        missing_date = as_of is None
        cfg = load_yaml("wacc")
        policy_cfg = (load_yaml("gt_policy").get("discount_rates") or {})
        answered = {q.id: q.answer for q in state.questions if q.answer}
        questions: list[Question] = []
        notes: list[str] = []
        if missing_date:
            if not any(q.field_path == "deal.valuation_date" and not q.answer for q in state.questions):
                questions.append(_q("deal:valuation_date", "deal.valuation_date",
                                    "The valuation date is not set, so dated market rates cannot be chosen."))
            notes.append("Valuation date is missing; dated market rates remain open.")
        if provisional:
            notes.append(f"The valuation date {date_text} is provisional.")
        checks: list[dict] = []
        root = self._pack(questions, notes)

        rf, tenors = self._yields(root, as_of, cfg, questions, notes) if as_of else (None, {})
        erp, erp_ref = self._erp(root, as_of, questions, notes) if as_of else (None, {})
        billing, countries = self._billing(state, ctx, cfg, as_of, answered, questions, notes, checks)
        crp = self._crp(root, as_of, cfg, countries, state, questions, notes) if as_of else None
        irp = self._irp(root, as_of, cfg, countries, state.deal.currency, answered, questions, notes) if as_of else None
        size = self._choice("wacc:size_premium", "wacc.size_premium", answered, questions,
                            cfg.get("size_premium_options") or [],
                            "What size premium should be added to the cost of equity?",
                            "size premium")
        facts = _csrp_facts(state)
        csrp = self._csrp(answered, cfg, questions)
        interest = self._interest(state, ctx)
        kd = self._kd(answered, cfg, crp, irp, billing, interest, questions)
        policy = self._policy(policy_cfg, cfg, state.deal.currency, answered, questions, notes)

        out = {
            "rf": rf, "rf_tenors": tenors, "erp": erp, "erp_reference": erp_ref,
            "crp": crp, "irp": irp, "billing": billing, "size_premium": size,
            "csrp": csrp, "csrp_facts": facts, "kd_addon": kd, "policy": policy,
            "irp_year_rule": answered.get("wacc:irp_year") or cfg.get("irp_year_rule")
            or ("valuation_year" if isinstance(irp, dict) and irp.get("year") else None),
            "irp_year_rule_note": None if cfg.get("irp_year_rule") or (
                isinstance(irp, dict) and irp.get("year")) else
            "Inflation year rule is not confirmed by GT.",
        }
        out = {k: v for k, v in out.items() if v is not None}
        probe = state.model_copy(deep=True)
        probe.wacc = out
        readback, read_notes = self._read_back(probe, ctx)
        notes.extend(read_notes)
        checks.extend(compute.compare_readback(probe, readback))
        out["readback"] = readback
        out["checks"] = checks
        self._band(readback, rf, erp, questions)
        return AgentResult(updates={"wacc": out}, questions=questions, notes=notes)

    def _pack(self, questions, notes):
        try:
            return rates.open_pack()
        except PackMissing as exc:
            questions.append(_q(
                "wacc:pack", "wacc.rf",
                f"The market data package is not installed ({exc.path}). "
                "Treasury yields, country risk and inflation cannot be read until it is."))
            notes.append("Market data package not installed.")
            return None

    def _yields(self, root, as_of, cfg, questions, notes):
        if root is None:
            return None, {}
        stale_days = int(cfg.get("stale_days") or 7)
        names = [cfg.get("rf_series") or "DGS20", *(cfg.get("tenor_series") or ["DGS1", "DGS2", "DGS3"])]
        problems = []
        found = {}
        for series in names:
            try:
                data, source = rates.load_fred(series, root)
            except FileNotFoundError:
                problems.append(f"{series}: no file in the pack")
                continue
            obs = rates.last_on_or_before(data, as_of)
            if obs is None:
                problems.append(f"{series}: no observation on or before {as_of.isoformat()} (file {source})")
                continue
            observed, value = obs
            age = (as_of - observed).days
            if age > stale_days:
                problems.append(
                    f"{series}: last observation {observed.isoformat()} in {source}, "
                    f"{age} days before {as_of.isoformat()}")
                notes.append(f"{series} is {age} days before the valuation date.")
            found[series] = _val(
                value, "%", "filled",
                f"Last {series} observation on or before {as_of.isoformat()} is {observed.isoformat()}.",
                [_src(source, f"{series} {observed.isoformat()} {value}")])
        if problems:
            questions.append(_q(
                "wacc:rates", "wacc.rf",
                "A Treasury yield is missing or more than 7 days before the valuation date. "
                + " ".join(problems)))
        rf_name = cfg.get("rf_series") or "DGS20"
        tenors = {name: found[name] for name in (cfg.get("tenor_series") or []) if name in found}
        return found.get(rf_name), tenors

    def _erp(self, root, as_of, questions, notes):
        row = _pick_erp(_erp_rows(), as_of)
        reference = {"damodaran_implied": None, "month": None, "file": None}
        if root is not None:
            path = rates.edition_on_or_before(rates.files_named(root, "damodaran_histimpl_"), as_of)
            if path is None:
                paths = rates.files_named(root, "damodaran_histimpl_")
                path = max(paths, key=lambda p: p.stat().st_mtime) if paths else None
            if path is not None:
                implied = rates.parse_implied_erp(path, as_of)
                if implied:
                    reference = {"damodaran_implied": implied[1], "month": implied[0], "file": path.name}
        if row is None:
            if reference["damodaran_implied"] is not None:
                questions.append(_q(
                    "wacc:erp", "wacc.erp",
                    "No equity risk premium in the Kroll table covers this valuation date."))
                notes.append(
                    f"Equity risk premium is Damodaran's implied premium for {reference['month']} "
                    f"({reference['file']}). The Kroll table has no row.")
                erp = _val(
                    float(reference["damodaran_implied"]), "%", "filled",
                    f"Damodaran implied equity risk premium for {reference['month']}. "
                    "The Kroll table has no row on or before the valuation date.",
                    [_src(reference["file"], f"Damodaran implied {reference['month']} "
                                             f"{reference['damodaran_implied']}")])
                return erp, reference
            questions.append(_q(
                "wacc:erp", "wacc.erp",
                "No equity risk premium in the Kroll table covers this valuation date. "
                "Damodaran's implied equity risk premium is not in the market data for this date."))
            notes.append("No ERP row on or before the valuation date.")
            return None, reference
        source = str(row.get("source") or "config/market/erp.yaml")
        erp = _val(float(row["erp_pct"]), "%", "filled",
                   f"Kroll row effective {row.get('effective_from')}. {row.get('basis') or ''}".strip(),
                   [_src(source, f"effective {row.get('effective_from')} erp_pct {row['erp_pct']}")])
        return erp, reference

    def _billing(self, state, ctx, cfg, as_of, answered, questions, notes, checks):
        patterns = billing_mod.patterns_from(cfg)
        reference = cfg.get("reference_currency") or "USD"
        currencies = cfg.get("currencies") or {}
        reads = _read_customers(state, ctx, notes)
        billing = {"shares": {}, "method": None, "quotes": [], "geographies": {},
                   "periods": [], "latest_fy": {}}
        countries = {"reference": reference, "second": None, "grouped": {}, "ready": False}
        told = next((answered[k] for k in ("wacc:billing_missing", "wacc:billing_unmapped") if answered.get(k)), None)
        if told:
            shares = billing_mod.shares_from_answer(told)
            if shares:
                if len([c for c in shares if c != reference]) > 1 and not answered.get("wacc:billing_group"):
                    answered = {**answered, "wacc:billing_group": "yes"}     # the split itself is the answer
                countries, part = self._slots({"by_currency": shares}, reference, currencies, [], answered,
                                              questions, checks, notes)
                billing.update(part)
                for value in billing["shares"].values():
                    value.update(status="overridden", reasoning="Consultant's answer.",
                                 sources=[_src("consultant", told).model_dump()])
                billing["method"] = "consultant"
                return billing, countries
            notes.append("The billing split could not be read; it must add to 100%.")
        if reads:
            units = {r.unit for r in reads if r.unit}
            if len(units) > 1:
                questions.append(_q(
                    "wacc:billing_units", "wacc.billing",
                    "The customer files are not in the same unit, so their revenue cannot be added. "
                    f"Units found: {', '.join(sorted(units))}."))
                return billing, countries
            rows = [row for read in reads for row in read.rows]
            years = sorted({y for row in rows for y in row.values})
            year = (billing_mod.last_full_year(as_of, state.deal.fiscal_year_end, years)
                    if as_of is not None else max(years, default=None))
            if as_of is None and year is not None:
                notes.append(f"Billing was totalled for the latest available year, {year}; the valuation date is missing.")
            if year is None:
                questions.append(_q(
                    "wacc:billing_year", "wacc.billing",
                    "No customer-revenue year ends on or before the valuation date, so the billing split "
                    "cannot be totalled."))
            else:
                totals = billing_mod.totals_from_rows(rows, year, patterns)
                if totals["unmapped_amount"] > sum(totals["by_currency"].values()):
                    # the file is split by something other than currency (products, plants): ask for the split once
                    questions.append(_ask_split())
                elif totals["unmapped"]:
                    questions.append(_q(
                        "wacc:billing_unmapped", "wacc.billing",
                        "These customer-file names do not map to a currency: "
                        + ", ".join(totals["unmapped"][:12])
                        + ". Which currency is each one billed in?"))
                else:
                    countries, billing = self._slots(
                        totals, reference, currencies, reads, answered, questions, checks, notes)
                    billing["method"] = "consultant" if "wacc:billing_group" in answered else "customer_file"
                    self._geography(billing, totals, [y for y in years if y <= year], reads, state, notes)
            return billing, countries
        doc_shares, quotes = self._billing_from_docs(state, ctx, notes)
        if doc_shares:
            fake = {"by_currency": doc_shares, "by_label": {}, "unmapped": []}
            countries, shares_part = self._slots(
                fake, reference, currencies, [], answered, questions, checks, notes)
            billing.update(shares_part)
            billing["method"] = "document"
            billing["quotes"] = quotes
            return billing, countries
        questions.append(_ask_split())
        # Nothing says how billing splits: take it all in the deal's currency, so country risk and the
        # inflation differential apply instead of dropping to zero. Low confidence; the question stays open.
        deal_cur = (state.deal.currency or (state.deal.base_unit or "").split("_")[0] or "").upper()
        if deal_cur and deal_cur != reference.upper():
            fake = {"by_currency": {deal_cur: 1.0}, "by_label": {}, "unmapped": []}
            countries, part = self._slots(fake, reference, currencies, [], answered, questions, checks, notes)
            billing.update(part)
            for value in billing["shares"].values():
                if isinstance(value, dict):
                    value.update(status="suggested", confidence="low", reasoning="",
                                 sources=[_src("default", f"all billing in {deal_cur}").model_dump()])
            billing["method"] = "deal_currency"
        return billing, countries

    def _slots(self, totals, reference, currencies, reads, answered, questions, checks, notes):
        amounts = totals["by_currency"]
        slots = billing_mod.two_slots(amounts, reference)
        if slots is None and amounts:
            shown = ", ".join(f"{k} {v / sum(amounts.values()):.1%}" for k, v in sorted(amounts.items()))
            questions.append(_q(
                "wacc:billing_group", "wacc.billing.shares",
                f"Billing is in more than two currencies ({shown}). "
                f"Currency 1 is {reference}. Reply 'yes' to put {reference} in currency 1 and combine "
                "the rest as currency 2 (country risk for currency 2 is then the billing-weighted "
                "average), or reply `USD | INR, AUD` with your own groups.",
                options=[f"Use {reference} as currency 1 and combine the rest as currency 2"]))
            if answered.get("wacc:billing_group"):
                slots = billing_mod.parse_grouping(answered["wacc:billing_group"], amounts, reference)
                if slots is None:
                    notes.append("The billing-group answer could not be read.")
        countries = {"reference": reference, "second": None, "grouped": {}, "ready": False}
        billing = {"shares": {}, "quotes": [], "geographies": {}, "periods": [], "latest_fy": {}}
        if slots is None:
            return countries, billing
        if not compute.shares_ok(slots["share1"], slots["share2"]):
            checks.append({
                "id": "wacc:shares", "name": "Billing shares sum to 1", "status": "fail",
                "message": f"{slots['share1']} + {slots['share2']} is outside 1 ± 0.001. Shares were not written.",
            })
            notes.append("Billing shares do not sum to 1; the share cells were not written.")
            return countries, billing
        status = "overridden" if answered.get("wacc:billing_group") else "filled"
        reason = "Consultant's grouping." if status == "overridden" else "Totalled from the customer file for the last full fiscal year."
        file = reads[0].file if reads else "document"
        billing["shares"] = {
            "currency1": _val(slots["share1"], "decimal", status, reason, [_src(file, reference)]),
            "currency2": _val(slots["share2"], "decimal", status, reason, [_src(file, slots.get("currency2") or "other")]),
        }
        countries = {"reference": reference, "second": slots.get("currency2"),
                     "grouped": slots.get("grouped") or {}, "ready": True,
                     "currencies": currencies}
        return countries, billing

    def _geography(self, billing, totals, years, reads, state, notes):
        if not totals or not years:
            return
        periods = [str(y) for y in years[-3:]]
        geos = billing_mod.top_geographies(totals["by_label"], [int(p) for p in periods])
        file_unit = next((r.unit for r in reads if r.unit), None)
        base = state.deal.base_unit or "INR_mn"
        stored = {}
        latest = {}
        from ppa.intake import units as units_mod
        for index, (label, by_year) in enumerate(geos, start=1):
            by_period = {}
            for period in periods:
                amount = by_year.get(int(period))
                if amount is None:
                    continue
                by_period[period] = _val(
                    amount, file_unit, "filled", "Customer-file revenue for this geography.",
                    [_src(reads[0].file, label)])
            stored[str(index)] = {
                "name": _val(label, None, "filled", "Name taken from the customer file.",
                             [_src(reads[0].file, label)]),
                "by_period": by_period,
            }
            if index <= 2 and periods:
                raw = by_year.get(int(periods[-1]))
                converted = None
                if raw is not None and file_unit:
                    try:
                        converted = units_mod.convert(raw, file_unit, base)
                    except (ValueError, KeyError):
                        converted = None
                if converted is not None:
                    latest["geo1" if index == 1 else "geo2"] = _val(
                        converted, base, "filled", f"Latest fiscal year, converted to {base}.",
                        [_src(reads[0].file, label)])
        billing["geographies"] = stored
        billing["periods"] = periods
        billing["latest_fy"] = latest
        if len(totals["by_label"]) > 3:
            notes.append(f"{len(totals['by_label'])} geographies; the three largest are written.")

    def _billing_from_docs(self, state, ctx, notes):
        pages = _doc_pages(state, ctx)
        if not pages:
            return None, []
        if ctx.llm is None:
            notes.append("No model is configured, so billing statements in documents were not searched.")
            return None, []
        from ppa.llm.provider import LLMError, LLMRequest
        excerpts = _excerpts(pages)
        if not excerpts:
            return None, []
        try:
            result = ctx.llm.complete(LLMRequest(
                agent=self.name, purpose="billing split", role="mapping", system_prompt_file=PROMPT,
                user_content=excerpts, schema=BillingExtract,
                cwd=ctx.llm_dir(self.name, "billing")))
        except LLMError as exc:
            notes.append(f"Model call for the billing split failed: {exc}")
            return None, []
        quotes = []
        for statement in result.data.statements:
            for name, doc_pages in pages:
                if locate(statement.quote, doc_pages):
                    parsed = billing_mod.shares_from_text(statement.quote)
                    quotes.append({"file": name, "quote": statement.quote[:200], "period": statement.period})
                    if parsed:
                        return parsed, quotes
                    break
            else:
                notes.append("A billing quote did not appear in the document and was dropped.")
        return None, quotes

    def _crp(self, root, as_of, cfg, countries, state, questions, notes):
        if root is None:
            return None
        paths = rates.files_named(root, "damodaran_ctryprem_")
        path = rates.edition_on_or_before(paths, as_of)
        if path is None:
            questions.append(_q(
                "wacc:crp", "wacc.crp",
                "No Damodaran country-risk edition dated on or before the valuation date is in the pack."))
            return None
        column = cfg.get("crp_column") or "Country Risk Premium"
        table = rates.parse_damodaran_crp(path, column)
        edition = rates.parse_edition(path.stem)
        edition_s = edition.isoformat() if edition else path.name
        currencies = cfg.get("currencies") or {}
        reference = countries.get("reference") or cfg.get("reference_currency") or "USD"
        meta = currencies.get(reference) or {}
        first = rates.lookup_country(table, meta.get("country") or cfg.get("reference_country") or "")
        out = {"edition": edition_s}
        if first is None:
            questions.append(_q(
                "wacc:crp_country", "wacc.crp.currency1",
                f"The Damodaran table ({path.name}) has no row for {meta.get('country') or reference} "
                f"in the column '{column}'."))
        else:
            out["currency1"] = _val(
                first, "decimal", "filled", f"{meta.get('country')} in {path.name}, column {column}.",
                [_src(path.name, meta.get("country"))])
        if not countries.get("ready"):
            self._deal_country_crp(out, table, path, column, cfg, state, questions)
            return out
        grouped = countries.get("grouped") or {}
        if not grouped and countries.get("second") is None:
            out["currency2"] = _val(0.0, "decimal", "filled",
                                    "No billing outside the reference currency.",
                                    [_src(path.name, "no second currency")])
            return out
        if countries.get("second") and len(grouped) <= 1:
            code = countries["second"]
            second_meta = currencies.get(code) or {}
            value = rates.lookup_country(table, second_meta.get("country") or "")
            if value is None:
                questions.append(_q(
                    "wacc:crp_country", "wacc.crp.currency2",
                    f"The Damodaran table ({path.name}) has no row for {second_meta.get('country') or code}."))
            else:
                out["currency2"] = _val(
                    value, "decimal", "filled", f"{second_meta.get('country')} in {path.name}.",
                    [_src(path.name, second_meta.get("country"))])
            return out
        by_code = {}
        missing = []
        for code in grouped:
            second_meta = currencies.get(code) or {}
            value = rates.lookup_country(table, second_meta.get("country") or "")
            if value is None:
                missing.append(second_meta.get("country") or code)
            else:
                by_code[code] = value
        if missing:
            questions.append(_q(
                "wacc:crp_country", "wacc.crp.currency2",
                "The Damodaran table has no row for: " + ", ".join(missing) + "."))
        else:
            blended = billing_mod.weighted_crp(grouped, by_code)
            if blended is not None:
                out["currency2"] = _val(
                    blended, "decimal", "filled",
                    "Billing-weighted average of the countries grouped into currency 2.",
                    [_src(path.name, ", ".join(sorted(grouped)))])
        return out

    def _deal_country_crp(self, out, table, path, column, cfg, state, questions):
        """Write Damodaran's premium for the deal currency's country when billing has not named one."""
        if out.get("currency2"):
            return
        code = (state.deal.currency or "INR").upper()
        meta = (cfg.get("currencies") or {}).get(code) or {}
        country = meta.get("country") or ""
        reference = (cfg.get("currencies") or {}).get(cfg.get("reference_currency") or "USD") or {}
        if not country or country == (reference.get("country") or cfg.get("reference_country")):
            return
        value = rates.lookup_country(table, country)
        if value is None:
            questions.append(_q(
                "wacc:crp_country", "wacc.crp.currency2",
                f"The Damodaran table ({path.name}) has no row for {country} "
                f"in the column '{column}'."))
            return
        out["currency2"] = _val(
            value, "decimal", "filled",
            f"{country} in {path.name}, column {column}.",
            [_src(path.name, country)])

    def _irp(self, root, as_of, cfg, countries, deal_currency, answered, questions, notes):
        rule = answered.get("wacc:irp_year") or cfg.get("irp_year_rule")
        note_needed = cfg.get("irp_year_rule") in (None, "")
        if root is None:
            return {"edition": None, "year": None, "year_rule": rule}
        path = rates.edition_on_or_before(rates.files_named(root, "imf_weo_"), as_of)
        if path is None:
            try:
                path = rates.fetch_weo_edition(root, as_of)
            except Exception as exc:
                notes.append(f"The IMF edition for {as_of.isoformat()} could not be downloaded: {exc}")
        if path is None:
            questions.append(_q(
                "wacc:irp_file", "wacc.irp",
                "No IMF World Economic Outlook edition dated on or before the valuation date is in the pack."))
            return {"edition": None, "year": None, "year_rule": rule}
        table = rates.parse_imf_weo(path)
        edition = rates.parse_edition(path.stem)
        currencies = cfg.get("currencies") or {}
        reference = countries.get("reference") or cfg.get("reference_currency") or "USD"
        series = {
            "currency1": _iso_series(table, currencies.get(reference)),
        }
        second = countries.get("second")
        grouped = countries.get("grouped") or {}
        if second and len(grouped) <= 1:
            series["currency2"] = _iso_series(table, currencies.get(second))
        elif grouped:
            series["currency2"] = _blended_inflation(table, currencies, grouped)
        elif countries.get("ready"):
            series["currency2"] = {y: 0.0 for y in range(as_of.year, as_of.year + 8)}
        elif (deal_currency or "INR").upper() != (reference or "USD").upper():
            series["currency2"] = _iso_series(
                table, currencies.get((deal_currency or "INR").upper()))
        use_default_year = note_needed and "wacc:irp_year" not in answered
        if use_default_year:
            questions.append(_q(
                "wacc:irp_year", "wacc.irp",
                "Which inflation year should be used?",
                options=list(compute.YEAR_RULES)))
        if not rule and not use_default_year:
            return {"edition": edition.isoformat() if edition else path.name, "year": None, "year_rule": None}
        out = {"edition": edition.isoformat() if edition else path.name,
               "year_rule": "valuation_year" if use_default_year else rule}
        for key, data in series.items():
            if (key == "currency2" and countries.get("ready") and not countries.get("second")
                    and not (countries.get("grouped") or {})):
                out[key] = _val(0.0, "%", "filled",
                                "No billing outside the reference currency, so this inflation is unused.",
                                [_src(path.name, "no second currency")])
                continue
            if not data:
                questions.append(_q(
                    "wacc:irp_country", f"wacc.irp.{key}",
                    f"The IMF file ({path.name}) has no inflation series for {key.replace('currency', 'currency ')}."))
                continue
            if use_default_year:
                value, label = compute.inflation_year(data, as_of.year)
                shown = "valuation_year" if label == str(as_of.year) else f"latest earlier year {label}"
            else:
                value, label = compute.inflation_for_rule(data, as_of.year, rule)
                shown = rule
            if value is None:
                questions.append(_q(
                    "wacc:irp_year_data", f"wacc.irp.{key}",
                    f"The IMF file has no inflation for {label} ({shown})."))
                continue
            out[key] = _val(value, "%", "overridden" if answered.get("wacc:irp_year") else "filled",
                            f"IMF {path.name}, {shown}, {label}.",
                            [_src(path.name, f"{shown} {label} {value}")])
            out["year"] = label
        return out

    def _choice(self, qid, path, answered, questions, options, text, label):
        opts = [float(x) for x in options]
        if qid in answered:
            rate = _match_option(answered[qid], opts)
            if rate is None:
                questions.append(_q(qid + "_format", path,
                                    f"The answer for {label} could not be read. Enter a percentage such as 0.5%."))
                return None
            return _val(rate, "decimal", "overridden", "Consultant's answer.",
                        [_src("consultant", answered[qid])])
        labels = [compute.pct_label(x) for x in opts]
        questions.append(_q(qid, path, text, options=labels))
        return _val(0.0, "decimal", "filled", f"Default {label}.",
                    [_src("default", f"{label} 0")])

    def _csrp(self, answered, cfg, questions):
        options = [float(x) for x in (cfg.get("csrp_options") or [])]
        if "wacc:csrp" in answered:
            rate = _match_option(answered["wacc:csrp"], options)
            if rate is None:
                questions.append(_q(
                    "wacc:csrp_format", "wacc.csrp",
                    "The company-specific risk premium could not be read. Enter a percentage such as 1.5%."))
                return None
            return _val(rate, "decimal", "overridden", "Consultant's answer.",
                        [_src("consultant", answered["wacc:csrp"])])
        labels = [compute.pct_label(x) for x in options]
        questions.append(_q(
            "wacc:csrp", "wacc.csrp",
            "What company-specific risk premium should be used?",
            options=labels))
        return _val(0.0, "decimal", "filled", "Default company-specific risk premium.",
                    [_src("default", "company-specific risk premium 0")])

    def _suggest_csrp(self, state, ctx, facts, options, notes):
        if not options:
            notes.append("No company-specific risk premium options are configured.")
            return None, "low", ""
        if ctx.llm is None:
            return _default_csrp(options, notes,
                                 "No model is configured, so the company-specific risk premium suggestion is 0%.")
        from ppa.llm.provider import LLMError, LLMRequest
        profile, pages = _profile(state, ctx)
        body = "Facts measured in Python:\n" + "\n".join(f"- {k}: {v}" for k, v in facts.items())
        body += "\n\nAllowed decimals: " + ", ".join(str(x) for x in options)
        if profile:
            body += "\n\nProfile:\n" + profile[:6000]
        try:
            result = ctx.llm.complete(LLMRequest(
                agent=self.name, purpose="csrp suggestion", role="judgement", system_prompt_file=PROMPT,
                user_content=body, schema=CsrpSuggestion, cwd=ctx.llm_dir(self.name, "csrp")))
        except LLMError as exc:
            return _default_csrp(options, notes,
                                 f"Model call for the company-specific risk premium failed: {exc}")
        data = result.data
        parsed = _match_option(str(data.suggested), options)
        chosen = parsed if parsed is not None and any(
            abs(parsed - float(opt)) <= 1e-9 for opt in options) else None
        if chosen is None:
            return _default_csrp(
                options, notes,
                "The suggested premium was not one of the allowed options, so the suggestion is 0%.")
        verified = True
        for quote in data.quotes:
            if not any(locate(quote, doc) for _, doc in pages):
                verified = False
        confidence = "medium" if verified else "low"
        if not verified and data.quotes:
            notes.append("A quote on the company-specific risk premium was not in the profile.")
        reasoning = "; ".join(data.factors)[:500] or "Suggested from the measured facts."
        return chosen, confidence, reasoning

    def _kd(self, answered, cfg, crp, irp, billing, interest, questions):
        options = [float(x) for x in (cfg.get("kd_addon_options") or [])]
        if "wacc:kd_addon" in answered:
            rate = _match_option(answered["wacc:kd_addon"], options)
            if rate is None:
                questions.append(_q(
                    "wacc:kd_addon_format", "wacc.kd_addon",
                    "The cost-of-debt add-on could not be read. Enter a percentage such as 2%."))
                return None
            return _val(rate, "decimal", "overridden", "Consultant's answer.",
                        [_src("consultant", answered["wacc:kd_addon"])])
        shares = (billing or {}).get("shares") or {}
        parts = [
            _filled_num(shares.get("currency1")), _filled_num(shares.get("currency2")),
            _filled_num((crp or {}).get("currency1")), _filled_num((crp or {}).get("currency2")),
            _filled_num((irp or {}).get("currency1")), _filled_num((irp or {}).get("currency2")),
        ]
        known = all(part is not None for part in parts)
        base = 0.0
        if known:
            share1, share2, crp1, crp2, inf1, inf2 = parts
            base = share1 * crp1 + share2 * crp2 + share2 * ((inf2 - inf1) / 100.0)
        lines = []
        for opt in options:
            lines.append(f"{compute.pct_label(opt)} gives {compute.pct_label(base + opt)}")
        lead = ("Pre-tax cost of debt is country risk plus the inflation differential plus this add-on. "
                if known else
                "Country risk and the inflation differential are not both in yet, so the figures below "
                "are the add-on alone. ")
        text = (lead + "Which add-on should be used? " + "; ".join(lines) + ".")
        if interest:
            text += f" A document states: \"{interest}\" That is information only."
        questions.append(_q("wacc:kd_addon", "wacc.kd_addon", text,
                            options=[compute.pct_label(x) for x in options]))
        return _val(0.0, "decimal", "filled", "Default cost-of-debt add-on.",
                    [_src("default", "cost-of-debt add-on 0")])

    def _policy(self, policy_cfg, cfg, currency, answered, questions, notes):
        india = (currency or "").upper() == "INR"
        defaults = (cfg.get("india_method") or {}) if india else {}
        method = "India method" if india else "default"
        fields = []
        for key, group in compute.POLICY_FIELDS:
            if group is None:
                raw = policy_cfg.get(key)
                path = f"policy.{key}"
                fallback = defaults.get(key, 0)
            else:
                raw = (policy_cfg.get(group) or {}).get(key)
                path = f"policy.{group}.{key}"
                fallback = (defaults.get(group) or {}).get(key, 0)
            fields.append((key, group, path, raw, fallback))
        out = {"premium_over_wacc": {}}
        pending_labels = []
        pending_index = []
        for index, (key, group, path, raw, fallback) in enumerate(fields):
            if raw is not None:
                node = _val(float(raw), "decimal", "filled", "Value from the GT policy file.",
                            [_src("config/gt_policy.yaml", path)])
            else:
                pending_labels.append(compute.POLICY_LABELS[index])
                pending_index.append((key, group))
                node = _val(float(fallback), "decimal", "filled",
                            f"{method}. Spec 04 states no figure for this input.",
                            [_src("default", method)])
            if group is None:
                out[key] = node
            else:
                out["premium_over_wacc"][key] = node
        if not pending_index:
            return out
        if "wacc:policy" in answered:
            parsed = _parse_list(answered["wacc:policy"])
            if parsed is None or len(parsed) != len(pending_index):
                questions.append(_q(
                    "wacc:policy_format", "wacc.policy",
                    f"Enter {len(pending_index)} decimals, in order, separated by commas: "
                    + "; ".join(pending_labels) + "."))
            else:
                for (key, group), number in zip(pending_index, parsed):
                    node = _val(number, "decimal", "overridden", "Consultant's answer for this deal.",
                                [_src("consultant", answered["wacc:policy"])])
                    if group is None:
                        out[key] = node
                    else:
                        out["premium_over_wacc"][key] = node
            return out
        questions.append(_q(
            "wacc:policy", "wacc.policy",
            "These discount-rate inputs are not in the policy file. Enter one decimal for each, "
            "in order, separated by commas. " + "; ".join(pending_labels) + ".",
        ))
        return out

    def _interest(self, state, ctx) -> str | None:
        for _name, pages in _doc_pages(state, ctx):
            sentence = billing_mod.interest_sentence(full_text(pages))
            if sentence:
                return sentence
        return None

    def _read_back(self, state, ctx):
        try:
            return evaluate(state, ctx.upload_dir), []
        except Exception as exc:
            notes = [f"Read-back did not run: {type(exc).__name__}: {exc}"]
            reported = {f"{sheet}!{cell}": {"unevaluated": notes[0]} for sheet, cell in READBACK}
            return reported, notes

    def _band(self, readback, rf, erp, questions):
        if _filled_num(rf) is None or _filled_num(erp) is None:
            return
        value = readback.get("!".join(cells.ref("wacc_us.wacc")))
        if isinstance(value, dict) or value is None:
            return
        if not (0.08 <= float(value) <= 0.25):
            questions.append(_q(
                "wacc:band", "wacc.readback",
                f"The weighted average cost of capital read back from the model is {float(value):.2%}, "
                "outside 8% to 25%."))


def _filled_num(node) -> float | None:
    if isinstance(node, dict) and node.get("status") in ("filled", "overridden") and node.get("value") is not None:
        return float(node["value"])
    return None


def _parse_list(text: str) -> list[float] | None:
    import re
    parts = [p for p in re.split(r"[,;]+", text or "") if p.strip()]
    out = []
    for part in parts:
        number = compute.parse_rate(part.strip())
        if number is None:
            return None
        out.append(number)
    return out


def _read_customers(state, ctx, notes):
    from ppa.intake import reading
    from ppa.intake.customers import read_customer_file
    fye_month = 3
    if state.deal.fiscal_year_end and "-" in state.deal.fiscal_year_end:
        try:
            fye_month = int(state.deal.fiscal_year_end.split("-", 1)[0])
        except ValueError:
            fye_month = 3
    found = []
    for record in state.files:
        if record.kind not in ("excel", "csv") or not record.uses & {"customer_list", "client_data"}:
            continue
        path = ctx.inputs.path(record.name)
        if not path.exists():
            notes.append(f"{record.original_name} is not in the upload folder.")
            continue
        try:
            chosen = reading.customer_sheets(state, record, ctx, "wacc", notes)
            if not chosen:
                continue
            read = read_customer_file(path, record.original_name, fye_month=fye_month, sheets=chosen[0],
                                      **reading.customer_skips(chosen[1]))
        except Exception as exc:
            notes.append(f"Could not read {record.original_name}: {type(exc).__name__}: {exc}")
            continue
        if unclear := reading.unchecked_columns(chosen[1], read):
            notes.append(f"{record.original_name}: not used: it is not clear that {', '.join(unclear)} holds amounts.")
            continue
        if read.found:
            found.append((record, read, reading.company_of(chosen[1].values())))
    own = reading.target_files(state, {r.name: (r.original_name, company) for r, _, company in found}, "wacc", notes)
    return [read for record, read, _ in found if record.name in own]


def _doc_pages(state, ctx):
    out = []
    for record in state.files:
        name = (record.original_name or "").lower().replace("_", " ").replace("-", " ")
        if not record.uses & {"tax_report", "business_profile"} and not any(
                key in name for key in ("fdd", "due diligence", "msa", "master service", "memorandum")):
            continue
        path = ctx.inputs.path(record.name)
        if not path.exists() or path.suffix.lower() not in (".pdf", ".docx", ".html", ".htm", ".txt"):
            continue
        if path.suffix.lower() == ".txt":
            text = path.read_text(encoding="utf-8", errors="replace")
            out.append((record.original_name, [(1, text)]))
            continue
        try:
            out.append((record.original_name, pages_of(path, allow_ocr=False)))
        except Exception:
            continue
    return out


def _excerpts(pages, limit: int = 12000) -> str:
    chunks = []
    size = 0
    for name, doc in pages:
        for pno, text in doc:
            for para in text.split("\n"):
                if not any(key in para.lower() for key in _DOC_KEYS):
                    continue
                piece = f"[{name} p.{pno}] {para.strip()}\n"
                if size + len(piece) > limit:
                    return "".join(chunks)
                chunks.append(piece)
                size += len(piece)
    return "".join(chunks)


def _profile(state, ctx):
    """Business-profile text, and the pages a quote has to appear in."""
    pages = []
    chunks = []
    for record in state.files:
        if "business_profile" not in record.uses:
            continue
        path = ctx.inputs.path(record.name)
        if not path.exists():
            continue
        if path.suffix.lower() == ".txt":
            text = path.read_text(encoding="utf-8", errors="replace")
            doc = [(1, text)]
        else:
            try:
                doc = pages_of(path, allow_ocr=False)
            except Exception:
                continue
        pages.append((record.original_name, doc))
        chunks.append(full_text(doc)[:4000])
    return "\n".join(chunks)[:8000], pages


def _csrp_facts(state) -> dict:
    cr = (state.intangibles or {}).get("customer_relationships") or {}
    years = list(cr.get("years") or [])
    latest = str(years[-1]) if years else None
    amounts = []
    for customer in cr.get("customers") or []:
        node = (customer.get("values") or {}).get(latest) if latest else None
        if isinstance(node, dict) and node.get("value"):
            amounts.append(float(node["value"]))
    amounts.sort(reverse=True)
    total = sum(amounts)
    target = _target_revenue(state)
    peer = _peer_median(state.comparables or {})
    return {
        "top_customer_share": (amounts[0] / total) if total else None,
        "top10_customer_share": (sum(amounts[:10]) / total) if total else None,
        "years_of_customer_history": len(years) or None,
        "years_of_financial_history": len(state.financials.periods_actual or []) or None,
        "target_revenue": target,
        "peer_median_revenue": peer,
        "target_over_peer_median": (target / peer) if target and peer else None,
    }


def _target_revenue(state) -> float | None:
    totals: dict[int, float] = {}
    for fid in REVENUE_IDS:
        for period, node in (state.financials.historicals.get(fid) or {}).items():
            value = node.value if hasattr(node, "value") else (node or {}).get("value") if isinstance(node, dict) else None
            parsed = parse_period(period)
            if value is not None and parsed:
                totals[parsed.fy] = totals.get(parsed.fy, 0.0) + float(value)
    if not totals:
        return None
    return totals[max(totals)]


def _peer_median(comp: dict) -> float | None:
    values = []
    for cand in comp.get("candidates") or []:
        if cand.get("status") == "excluded":
            continue
        for key in ("revenue", "revenue_cr", "sales"):
            if cand.get(key) is not None:
                try:
                    values.append(float(cand[key]))
                except (TypeError, ValueError):
                    pass
                break
    if not values:
        return None
    values.sort()
    mid = len(values) // 2
    if len(values) % 2:
        return values[mid]
    return (values[mid - 1] + values[mid]) / 2


def _iso_series(table: dict, meta: dict | None) -> dict[int, float] | None:
    if not meta:
        return None
    for key in (meta.get("iso3"), meta.get("iso")):
        if key and str(key).upper() in table:
            return table[str(key).upper()]
    return None


def _blended_inflation(table, currencies, grouped: dict[str, float]) -> dict[int, float] | None:
    series = {}
    weights = {}
    for code, share in grouped.items():
        data = _iso_series(table, currencies.get(code))
        if not data:
            return None
        weights[code] = (data, share)
    years = set()
    for data, _share in weights.values():
        years.update(data)
    out = {}
    total = sum(share for _data, share in weights.values()) or 1.0
    for year in years:
        if any(year not in data for data, _share in weights.values()):
            continue
        out[year] = sum(data[year] * share for data, share in weights.values()) / total
    return out or None


def _inflation_preview(series: dict, year: int) -> str:
    parts = []
    for key, data in series.items():
        label = "currency 1" if key == "currency1" else "currency 2"
        if not data:
            parts.append(f"{label}: not in the IMF file")
            continue
        bits = []
        for rule in compute.YEAR_RULES:
            value, tag = compute.inflation_for_rule(data, year, rule)
            bits.append(f"{rule} {tag} {value if value is not None else 'missing'}")
        parts.append(f"{label}: " + "; ".join(bits))
    return " ".join(parts)
