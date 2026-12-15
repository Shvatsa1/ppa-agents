"""SPA Reader agent (CLAUDE.md 8.2): consideration and key terms, each with clause, page and quote.

  1. text    PDF/Word/HTML -> clause-numbered passages with page numbers      ppa.intake.doc_text
             SPA first, then any file tagged `deal_doc` (funds flow, closing statement)
  2. search  score passages by section keywords; send the preamble + relevant clauses only
             (the whole text when it is short)
  3. extract one model call -> SpaExtraction (amounts as written, quotes, clause refs)
  4. verify  every quote must appear verbatim in the document, else confidence drops to low;
             page numbers are re-derived from where the quote actually is
  5. compute amounts parsed and converted in Python; total excluding contingent consideration
             summed in Python; escrow carved out of cash is never added twice; earn-out is never
             summed into the total and is flagged for fair valuation
  6. ask     earn-out fair value, deferred-consideration discounting, completion adjustments,
             anything missing (no price found = blocking)
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.agents.spa_reader.schema import Cite, SpaExtraction
from ppa.intake.about import waiting
from ppa.intake import doc_text, units
from ppa.state.models import (Consideration, ConsiderationItem, DealState, Question, SourceRef, Val)

PROMPT = Path(__file__).with_name("prompt.md")
KEYWORDS = {
    "purchase price": 3, "consideration": 3, "earn-out": 3, "earn out": 3, "earnout": 3, "deferred": 2,
    "escrow": 2, "holdback": 2, "retention": 1, "closing date": 2, "completion date": 2, "closing payment": 2,
    "adjustment": 2, "working capital": 2, "net debt": 2, "locked box": 2, "leakage": 1, "sale shares": 2,
    "non-compete": 2, "non compete": 2, "restrictive covenant": 2, "compete": 1, "solicit": 1,
    "shares": 1, "per cent": 1, "%": 1, "inr": 1, "rs.": 1, "usd": 1, "payable": 1, "contingent": 2,
    "definitions": 1, "means": 0.5,
    # deal structure, currency and terms needed downstream (PPA inputs)
    "subscription": 2, "subscribe": 1, "slump sale": 3, "business transfer": 3, "going concern": 1,
    "asset purchase": 2, "merger": 1, "amalgamation": 1, "peg": 2, "target working capital": 3,
    "normalised working capital": 2, "normalized working capital": 2, "transaction costs": 2,
    "transaction expenses": 2, "indemnif": 2, "specific indemnit": 3, "governing law": 2,
    "consideration shares": 3, "issue price": 2, "allot": 1, "ebitda": 2, "revenue target": 3,
    "milestone": 2, "tranche": 2, "pre-existing": 1, "settlement of": 1,
}
# Topics that must each get passages even when one long section scores higher (see doc_text.select).
TOPICS = {
    "price": ["purchase price", "consideration", "subscription amount", "subscription price"],
    "earn_out": ["earn-out", "earn out", "earnout", "milestone", "contingent consideration", "deferred consideration"],
    "closing": ["closing date", "completion date", "closing shall", "completion shall"],
    "adjustment": ["working capital", "net debt", "locked box", "leakage", "adjustment amount"],
    "structure": ["slump sale", "business transfer", "subscribe", "sale shares", "asset purchase"],
    "covenants": ["non-compete", "non compete", "restrictive covenant"],
    "indemnity": ["specific indemnit", "escrow", "holdback", "retention amount"],
    "law": ["governing law"],
}
SHORT_DOC_CHARS = 18_000
DEAL_DOC_CHARS = 6_000
MAX_EXCERPT_CHARS = 36_000
ADDS_TO_PRICE = {"cash_at_close", "deferred", "equity_issued", "seller_note"}


def _qid(*parts: str) -> str:
    return "spa_reader:" + ":".join(re.sub(r"\s+", "_", p) for p in parts)


class SpaReaderAgent(Agent):
    name = "spa_reader"
    title = "SPA reader"
    phase = 1
    reads = ["files", "deal.base_unit"]
    writes = ["consideration", "deal.valuation_date", "deal.target", "deal.acquirer", "deal.sellers",
              "deal.pct_acquired", "deal.deal_structure", "deal.prefilled"]
    description = ("Consideration components, payment dates and deal terms from the SPA and deal documents, "
                   "each with clause, page and quote.")

    def precheck(self, state: DealState) -> str | None:
        if not any(f.role == "spa" for f in state.files):
            return "Upload the SPA (PDF or Word) and tag it as 'SPA'." + waiting(state)
        return None

    def run(self, state: DealState, ctx: RunContext) -> AgentResult:
        notes: list[str] = []
        questions: list[Question] = []
        spas = sorted((f for f in state.files if f.role == "spa"),
                      key=lambda f: {"pdf": 0, "word": 1, "html": 2}.get(f.kind, 3))
        f = spas[0]
        if len(spas) > 1:
            notes.append(f"Read {f.original_name}; also tagged as SPA but not read: "
                         + ", ".join(s.original_name for s in spas[1:]) + " (assumed to be the same agreement).")
        try:
            pages = doc_text.pages_of(ctx.upload_dir / f.name)
        except Exception as exc:
            pages = []
            notes.append(f"Could not read {f.original_name}: {type(exc).__name__}: {exc}")
        text = doc_text.full_text(pages)
        if len(text.strip()) < 200:
            questions.append(Question(
                id=_qid("unreadable", f.name), agent=self.name, field_path="consideration", blocking=True,
                text=f"{f.original_name} has almost no machine-readable text (scanned?). Upload a text PDF or "
                     "the Word version."))
            return AgentResult(updates={}, questions=questions, notes=notes)

        # 2. section search
        ps = doc_text.passages(pages)
        if len(text) <= SHORT_DOC_CHARS:
            chosen = ps
            notes.append(f"{f.original_name}: {len(pages)} page(s), {len(ps)} clauses: short enough to read in full.")
        else:
            chosen = doc_text.select(ps, KEYWORDS, TOPICS, MAX_EXCERPT_CHARS)
            size = sum(len(p.text) for p in chosen)
            notes.append(f"{f.original_name}: {len(pages)} pages, {len(ps)} clauses; sent {len(chosen)} relevant "
                         f"clauses ({size:,} chars) to the model.")
        excerpt = "\n\n".join(f"[p.{p.page} · {('clause ' + p.clause) if p.clause else 'preamble'}]\n{p.text}"
                              for p in chosen)

        # other deal documents (funds flow, closing statement): relevant passages only, capped
        docs: list[tuple[str, list]] = [(f.original_name, pages)]
        for d in (d for d in state.files if "deal_doc" in d.uses and d.role != "spa" and d.kind in ("pdf", "word", "html")):
            try:
                d_pages = doc_text.pages_of(ctx.upload_dir / d.name)
            except Exception as exc:
                notes.append(f"Could not read {d.original_name}: {type(exc).__name__}: {exc}")
                continue
            d_ps = [p for p in doc_text.passages(d_pages) if doc_text.score(p, KEYWORDS) >= 2]
            d_ps = sorted(d_ps, key=lambda p: -doc_text.score(p, KEYWORDS))
            picked, size = [], 0
            for p in d_ps:
                if size > DEAL_DOC_CHARS:
                    break
                picked.append(p)
                size += len(p.text)
            if picked:
                docs.append((d.original_name, d_pages))
                excerpt += f"\n\n=== Document: {d.original_name} ===\n\n" + "\n\n".join(
                    f"[p.{p.page} · {('clause ' + p.clause) if p.clause else 'text'}]\n{p.text}"
                    for p in sorted(picked, key=lambda p: (p.page, d_ps.index(p))))
                notes.append(f"Also read {len(picked)} relevant passage(s) from deal document {d.original_name}.")
        all_text = "\n".join(doc_text.full_text(pg) for _, pg in docs)

        # 3. extract
        if ctx.llm is None:
            raise RuntimeError("SPA reader needs a model connection")
        from ppa.llm.provider import LLMError, LLMRequest, PolicyDenied
        try:
            res = ctx.llm.complete(LLMRequest(
                agent=self.name, purpose=f"extract consideration · {f.original_name}", role="judgement",
                system_prompt_file=PROMPT, schema=SpaExtraction, cwd=ctx.llm_dir(self.name, "extract"),
                user_content=f"Document: {f.original_name}\n\n{excerpt}"))
        except PolicyDenied as exc:
            questions.append(Question(id=_qid("policy"), agent=self.name, field_path="consideration", blocking=True,
                                      text=f"The model call was blocked by policy: {exc}. Enter the "
                                           "consideration terms manually."))
            return AgentResult(updates={}, questions=questions, notes=notes)
        except LLMError as exc:
            questions.append(Question(id=_qid("model"), agent=self.name, field_path="consideration", blocking=True,
                                      text=f"The model was unavailable ({exc}). Re-run, or enter the "
                                           "consideration terms manually."))
            return AgentResult(updates={}, questions=questions, notes=notes)
        x: SpaExtraction = res.data

        # 4–5. verify + compute
        base = state.deal.base_unit or "INR_mn"
        unverified: list[str] = []

        def ref(c: Cite | None) -> tuple[SourceRef | None, bool]:
            if c is None:
                return None, False
            for name, pg in docs:                    # SPA first, then deal documents
                page = doc_text.locate(c.quote, pg)
                if page is not None:
                    return SourceRef(file=name, page=page, clause=c.clause, quote=c.quote[:200]), True
            unverified.append(c.quote[:60])
            return SourceRef(file=f.original_name, page=c.page, clause=c.clause, quote=c.quote[:200]), False

        items: list[ConsiderationItem] = []
        for comp in x.components:
            src, ok = ref(comp.cite)
            parsed = units.parse_amount(comp.amount_text)
            in_doc = bool(comp.amount_text) and doc_text.norm(comp.amount_text) in doc_text.norm(all_text)
            value, unit, why = None, base, None
            if parsed:
                amount, cur = parsed
                try:
                    value = round(units.convert(amount, cur, base), 6)
                except ValueError:
                    value, unit = amount, cur
                    why = f"Stated in {cur}; no FX conversion applied."
            conf = "high" if (ok and in_doc and parsed) else ("medium" if ok and parsed else "low")
            items.append(ConsiderationItem(
                type=comp.type, description=comp.description,
                amount=Val[float](value=value, unit=unit, currency=state.deal.currency, sources=[src] if src else [],
                                  confidence=conf, status="filled" if value is not None else "needs_answer",
                                  set_by=self.name,
                                  reasoning="; ".join(x for x in (
                                      f"As written: {comp.amount_text}" if comp.amount_text else None,
                                      "maximum (cap), not expected value" if comp.amount_is_maximum else None,
                                      f"carved out of {comp.part_of_component}" if comp.part_of_component else None,
                                      why) if x)),
                timing=comp.timing, conditions=comp.conditions,
                needs_fair_value=comp.type == "contingent_earnout"))

        addends = [i for i in items if i.type in ADDS_TO_PRICE and i.amount.value is not None
                   and (i.amount.unit == base)]
        total = None
        if addends:
            total = Val[float](
                value=round(sum(i.amount.value for i in addends), 6), unit=base, status="filled",
                confidence=min((i.amount.confidence for i in addends), key=["low", "medium", "high"].index),
                set_by=self.name, sources=[s for i in addends for s in i.amount.sources],
                reasoning="Python sum of " + " + ".join(f"{i.type.replace('_', ' ')} {i.amount.value:,.1f}"
                                                         for i in addends)
                          + ". Excludes contingent consideration and escrow carved out of cash.")
        earn = [i for i in items if i.type == "contingent_earnout" and i.amount.value is not None]
        cmax = None
        if earn:
            cmax = Val[float](value=round(sum(i.amount.value for i in earn), 6), unit=base, status="filled",
                              set_by=self.name, sources=[s for i in earn for s in i.amount.sources],
                              reasoning="Face value of earn-out maximum(s). This is NOT the fair value: the "
                                        "fair value at closing must be estimated separately.")

        def dval(d) -> Val[str] | None:
            if d is None:
                return None
            src, ok = ref(d.cite)
            iso = d.iso if d.iso and _valid_iso(d.iso) and _date_in_quote(d.iso, d.cite.quote) else None
            return Val[str](value=iso, sources=[src] if src else [], set_by=self.name,
                            confidence="high" if (ok and iso) else "low",
                            status="filled" if iso else "needs_answer",
                            reasoning=None if iso else "Date not confirmed in the quoted text.")

        for it, comp in zip(items, x.components):
            it.due_date = dval(comp.due_date)

        pct = None
        if x.pct_acquired_text:
            m = re.search(r"(\d+(?:\.\d+)?)\s*(%|per\s*cent|percent)", x.pct_acquired_text, re.I)
            src, ok = ref(x.pct_cite)
            if m:
                pct = Val[float](value=float(m.group(1)), unit="%", sources=[src] if src else [],
                                 confidence="high" if ok else "low", status="filled", set_by=self.name,
                                 reasoning=f"As written: {x.pct_acquired_text}")
        adjustments = []
        for a in x.adjustments:
            src, ok = ref(a.cite)
            adjustments.append({"kind": a.kind, "description": a.description, "verified": ok,
                                "source": src.model_dump() if src else None})
        nc = []
        for n in x.non_compete:
            src, ok = ref(n.cite)
            nc.append({"who": n.who, "duration": n.duration_text, "scope": n.scope, "verified": ok,
                       "source": src.model_dump() if src else None})

        def terms(entries, fields: tuple[str, ...]) -> list[dict]:
            out = []
            for e in entries:
                src, ok = ref(e.cite)
                out.append({k: getattr(e, k) for k in fields} | {"verified": ok,
                                                                  "source": src.model_dump() if src else None})
            return out

        def sval(text: str | None, cite: Cite | None, value: str | None = None) -> Val[str] | None:
            if not text:
                return None
            src, ok = ref(cite)
            return Val[str](value=value or text, sources=[src] if src else [], set_by=self.name,
                            confidence="high" if ok else "low", status="filled",
                            reasoning=f"As written: {text}" if value and value != text else None)

        currency_code = _currency_code(x.currency_text)
        peg = None
        if x.working_capital_peg_text:
            src, ok = ref(x.peg_cite)
            peg = {"text": x.working_capital_peg_text, "verified": ok, "source": src.model_dump() if src else None}

        con = Consideration(
            price_mechanism=x.price_mechanism, items=items, total_excl_contingent=total, contingent_max=cmax,
            parties={k: v for k, v in (("buyer", x.buyer), ("sellers", ", ".join(x.sellers)),
                                       ("target", x.target)) if v},
            signing_date=dval(x.signing_date), closing_date=dval(x.closing_date), pct_acquired=pct,
            adjustments=adjustments, non_compete={"covenants": nc} if nc else None, source_file=f.original_name,
            deal_structure=sval(x.deal_structure.replace("_", " ") if x.deal_structure else None, x.structure_cite,
                                x.deal_structure),
            currency=sval(x.currency_text, x.currency_cite, currency_code),
            earn_out_terms=terms(x.earn_out_terms, ("metric", "periods", "thresholds_text", "payout_formula_text",
                                                    "cap_text", "payment_dates_text")),
            working_capital_peg=peg,
            transaction_costs=terms(x.transaction_costs, ("description", "amount_text")),
            share_consideration=terms(x.share_consideration, ("issuer", "number_of_shares_text", "issue_price_text")),
            pre_existing_relationships=terms(x.pre_existing_relationships, ("description", "amount_text")),
            specific_indemnities=terms(x.specific_indemnities, ("matter", "amount_text")),
            governing_law=sval(x.governing_law, x.law_cite),
            source_files=[n for n, _ in docs],
            terms={"open_points": x.open_points, "unverified_quotes": unverified,
                   "model_cost_usd": res.total_cost_usd})
        updates: dict = {"consideration": con}

        # valuation date: suggest the closing date unless the analyst has set one
        cd = con.closing_date.value if con.closing_date else None
        prev_suggested = (state.consideration.closing_date.value
                          if state.consideration.closing_date else None)
        if cd and (not state.deal.valuation_date or state.deal.valuation_date == prev_suggested):
            updates["deal.valuation_date"] = cd
            notes.append(f"Valuation date suggested as the closing date {cd} (clause "
                         f"{con.closing_date.sources[0].clause if con.closing_date.sources else '?'}).")

        # deal set-up fields: fill only what the analyst left empty (or what this agent filled before)
        filled = _deal_fields(state, self.name, {
            "target": x.target or "", "acquirer": x.buyer or "", "sellers": ", ".join(x.sellers),
            "pct_acquired": pct.value if pct else None, "deal_structure": x.deal_structure})
        if filled:
            updates.update({f"deal.{k}": v for k, v in filled.items()})
            updates["deal.prefilled"] = {**state.deal.prefilled, **{k: self.name for k in filled}}
            notes.append("Deal set-up filled from the SPA: " + ", ".join(sorted(filled)) + ".")

        # 6. questions
        if currency_code and currency_code != state.deal.currency:
            questions.append(Question(
                id=_qid("currency"), agent=self.name, field_path="deal.currency",
                text=f"The SPA states the price in {x.currency_text}, but the deal currency is "
                     f"{state.deal.currency}. Which currency should the valuation use?",
                options=[f"Use {currency_code}", f"Keep {state.deal.currency} (I will give the exchange rate)"]))
        lab = units.LABELS.get(base, base)
        if not any(i.type in ADDS_TO_PRICE for i in items):
            questions.append(Question(id=_qid("no_price"), agent=self.name, field_path="consideration.items",
                                      blocking=True, text=f"No purchase price was found in {f.original_name}. "
                                      "Which clause sets the consideration?"))
        for i, it in enumerate(items):
            s = it.amount.sources[0] if it.amount.sources else None
            where = f" (clause {s.clause}, p.{s.page})" if s else ""
            if it.type == "contingent_earnout":
                questions.append(Question(
                    id=_qid("earnout_fv", str(i)), agent=self.name, field_path=f"consideration.items.{i}",
                    text=(f"Earn-out{where}: up to {it.amount.value:,.1f} {lab}" if it.amount.value is not None
                          else f"Earn-out{where}") + f" — {it.conditions or it.description}. Its fair value at "
                    "closing is part of consideration and must be estimated (scenario / Monte Carlo). Provide the "
                    "fair value, or the probability-weighted scenarios to use.",
                    options=["I will provide the fair value", "Use scenarios (I will upload them)",
                             "Treat as compensation, not consideration (explain)"]))
            elif it.type == "deferred":
                questions.append(Question(
                    id=_qid("deferred_pv", str(i)), agent=self.name, field_path=f"consideration.items.{i}",
                    text=f"Deferred consideration{where} of {it.amount.value or 0:,.1f} {lab}, {it.timing or 'timing per SPA'}. "
                         "Should it be discounted to present value at the closing date?",
                    options=["Yes — discount at the buyer's incremental borrowing rate",
                             "No — immaterial, use face value"]))
            elif it.amount.value is None and it.type != "escrow_holdback":
                questions.append(Question(
                    id=_qid("amount", str(i)), agent=self.name, field_path=f"consideration.items.{i}",
                    text=f"{it.description}{where}: the amount could not be read. What is it ({lab})?"))
        if adjustments:
            kinds = ", ".join(sorted({a["kind"].replace("_", " ") for a in adjustments}))
            if x.price_mechanism == "locked_box":
                questions.append(Question(
                    id=_qid("adjustments"), agent=self.name, field_path="consideration.adjustments",
                    text="The price is fixed under a locked box; the Sellers must repay any leakage since the locked "
                         "box date. Has any leakage been identified? If so, enter the amount; otherwise the stated "
                         "price is used.",
                    options=["No leakage identified — use the stated price", "Leakage identified (I will enter it)"]))
            else:
                questions.append(Question(
                    id=_qid("adjustments"), agent=self.name, field_path="consideration.adjustments",
                    text=f"The price is adjusted for {kinds} under completion accounts. Has the final adjustment "
                         "been agreed? If so, enter the amount; otherwise the unadjusted price is used for now.",
                    options=["Final adjustment agreed (I will enter it)", "Not yet — use the unadjusted price"]))
        if not cd:
            questions.append(Question(id=_qid("closing_date"), agent=self.name, field_path="deal.valuation_date",
                                      text="No specific closing date was found. What is the acquisition (valuation) date?"))
        for k, p in enumerate(x.open_points[:5]):
            questions.append(Question(id=_qid("open", str(k)), agent=self.name, field_path="consideration.terms",
                                      text=f"From the SPA: {p}"))
        if unverified:
            notes.append(f"{len(unverified)} quote(s) could not be found verbatim in the document and are marked "
                         "low confidence: please check them.")
        n_amt = sum(1 for i in items if i.amount.value is not None)
        notes.insert(0, f"Found {len(items)} consideration component(s) ({n_amt} with amounts)"
                        + (f"; total excluding contingent = {total.value:,.1f} {lab}" if total else "")
                        + (f"; earn-out up to {cmax.value:,.1f} {lab} (fair value needed)" if cmax else "") + ".")
        return AgentResult(updates=updates, questions=questions, notes=notes)


CURRENCIES = [(r"\binr\b|\brs\b\.?|\brupees?\b|₹", "INR"),
              (r"\busd\b|\bus\$|\bu\.s\. dollars?\b|\bdollars?\b|\$", "USD"),
              (r"\beur\b|\beuros?\b|€", "EUR"), (r"\bgbp\b|\bpounds? sterling\b|£", "GBP")]


def _currency_code(text: str | None) -> str | None:
    if not text:
        return None
    low = text.lower()
    return next((code for pat, code in CURRENCIES if re.search(pat, low)), None)


def _deal_fields(state: DealState, agent: str, found: dict) -> dict:
    """Values to write into the deal set-up. A field is written only when it is empty, or when this
    agent filled it on an earlier run; anything the analyst entered is left alone."""
    out = {}
    for field, value in found.items():
        if value in (None, ""):
            continue
        current = getattr(state.deal, field)
        if current in (None, "") or state.deal.prefilled.get(field) == agent:
            if current != value:
                out[field] = value
    return out


def _valid_iso(s: str) -> bool:
    try:
        date.fromisoformat(s)
        return True
    except ValueError:
        return False


MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]


def _date_in_quote(iso: str, quote: str) -> bool:
    """The ISO date the model returned must be visibly stated in its own quote (day, month, year)."""
    d = date.fromisoformat(iso)
    q = quote.lower()
    if str(d.year) not in q:
        return False
    month_ok = MONTHS[d.month - 1] in q or MONTHS[d.month - 1][:3] in q or re.search(
        rf"\b0?{d.day}[./-]0?{d.month}[./-]", q)
    return bool(month_ok) and bool(re.search(rf"\b0?{d.day}(st|nd|rd|th)?\b", q))
