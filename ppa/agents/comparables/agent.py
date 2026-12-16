"""Comparables: listed Indian peers, weekly betas, leverage, unlevered beta and D/E.

The model picks a business description, industries and a similarity score. Python computes
every figure. Selection cells stay suggested until the consultant approves the peer set
(or auto_approve is on, for a command-line test).
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from ppa.agents.base import Agent, AgentResult, RunContext
from ppa.agents.comparables import documents
from ppa.agents.comparables.compute import (
    apply_filters, beta_key, mark_target, is_us, us_ticker, closest_window, coverage_end, debt_equity,
    dedupe, fill_missing_tax, index_plan, manual_leverage, page_bits, peer_edits,
    point_leverage, price_on, quote_in, read_peer_export, resolve_index, selection_stat,
    settings_from, trim_candidates, ymd, is_approve, is_retry,
)
from ppa.agents.comparables.schema import IndustryChoice, PeerBatch, TargetProfile, WebPeers
from ppa.agents.comparables.sources import LiveScreener, PackReader, ScreenerDown
from ppa.market.beta import mark_masked, trading_as_of, weekly_beta, window_start
from ppa.market.pack import PackMissing
from ppa.state.models import DealState, Question

PROMPT = Path(__file__).with_name("prompt.md")
NAME = "comparables"
BATCH = 20


def _qid(slug: str) -> str:
    return f"{NAME}:{slug}"


ENOUGH_NAMES = 8                    # about half the names drop out on beta or balance sheet


class ComparablesAgent(Agent):
    name = NAME
    title = "Comparables"
    phase = 2
    built = True
    reads = ["files", "deal.valuation_date", "deal.currency", "financials", "consideration"]
    writes = ["comparables"]
    required = []
    description = "Listed peers, weekly betas and unlevered beta for the CIQ sheet."
    reader = None
    screener = None

    def run(self, state: DealState, ctx: RunContext) -> AgentResult:
        notes: list[str] = []
        questions: list[Question] = []
        settings = settings_from(ctx.options, _texts(state, "beta_settings"))
        from ppa.state.dates import effective_valuation_date
        valuation_text, provisional = effective_valuation_date(state)
        valuation = _parse_date(valuation_text)
        if valuation is None:
            if not any(q.field_path == "deal.valuation_date" and not q.answer for q in state.questions):
                questions.append(_question("deal:valuation_date", "deal.valuation_date", True,
                                           "What is the valuation date? Enter it as YYYY-MM-DD."))
            notes.append("Valuation date is missing; date-dependent peer measures are pending.")
        elif provisional:
            notes.append(f"The valuation date {valuation.isoformat()} is provisional.")

        reader = self.reader or PackReader()
        screener = self.screener or LiveScreener()
        try:
            coverage = reader.coverage()
        except PackMissing as exc:
            questions.append(_question(
                "pack", "comparables", True,
                f"The market data package is not available ({exc}). "
                "Install it before peer betas can be computed."))
            return AgentResult(questions=questions, notes=[str(exc)])
        end = coverage_end(coverage)
        if valuation is not None and end is not None and end < valuation:
            questions.append(_question(
                "pack", "comparables", True,
                f"Prices in the market data package end on {end.isoformat()}, "
                f"before the valuation date {valuation.isoformat()}."))
            return AgentResult(
                updates={"comparables": {"settings": settings, "candidates": [], "sources": [
                    {"file": "manifest.json", "quote": f"prices end {end.isoformat()}"}]}},
                questions=questions,
                notes=[f"Pack prices end {end.isoformat()}."])

        prev = state.comparables or {}
        collected = documents.collect(state, ctx)
        profile, failed_profile = self._profile(ctx, collected, prev, notes)
        if not collected["text"]:
            questions.append(_question(
                "describe", "comparables.target_profile", True,
                "Describe the target's business in one paragraph: what it sells, to whom, and how it delivers."))

        export_rows = _read_exports(state, ctx, reader, notes)
        discover = bool((ctx.options or {}).get("discover"))
        if valuation is None:
            candidates = [_shell(symbol, _security_name(reader, symbol), "typed") for symbol in _typed_symbols(ctx)]
            candidates.extend(_shell(row["mapped_symbol"], row.get("company") or row["mapped_symbol"], "export")
                              for row in export_rows if row.get("mapped_symbol"))
        else:
            candidates = self._universe(
                ctx, reader, screener, profile, export_rows, discover, valuation, notes, prev, collected["digest"],
                state.deal.target or "")
        _apply_edits(candidates, _texts(state, "peers"), reader)
        self._describe_pages(candidates, screener, notes)
        if not (export_rows and not discover):
            self._add_industry_peers(candidates, screener, notes)
        candidates = trim_candidates(dedupe(candidates), settings)
        self._describe_pages(candidates, screener, notes)
        self._judge(ctx, candidates, profile, prev, notes)
        if collected["text"] and (failed_profile or getattr(self, "_judge_failed", False)):
            _ask(questions, self._follow(
                state, "model_failed", "comparables", True,
                "A comparison of the target with listed companies did not complete. "
                "Answer Reviewed after choosing the peers by hand, or run again.",
                ["Reviewed"], lambda text: (text or "").strip().casefold() == "reviewed"))

        pack_error = (_measure(candidates, reader, screener, settings, profile, valuation, state, notes)
                      if valuation is not None else None)
        if pack_error is not None:
            questions.append(_question(
                "pack", "comparables", True,
                f"The market data package could not be read ({pack_error})."))
        manual = {}
        for text in _texts(state, "screener"):
            if not is_retry(text):
                manual.update(manual_leverage(text))
        for candidate in candidates:
            if candidate["symbol"] in manual and candidate.get("de") is None:
                debt, equity = manual[candidate["symbol"]]
                candidate["de"] = debt_equity(debt, equity)
                candidate.setdefault("leverage", {})
                candidate["leverage"].update({
                    "debt_cr": debt, "market_cap_cr": equity, "de": candidate["de"],
                    "shares_source": "consultant", "debt_basis": "consultant", "unit": "INR_crore",
                })
                _attach(candidate, settings)
        missing_pages = [c["symbol"] for c in candidates if c.get("page_missing") and _needs_measure(c, settings)
                         and c.get("de") is None]
        if missing_pages:
            listed = ", ".join(missing_pages[:12])
            _ask(questions, self._follow(
                state, "screener", "comparables", True,
                "Screener could not be reached. For each peer type debt and the market value of equity "
                f"in INR crore, for example `{missing_pages[0]} debt=10 equity=200`. "
                f"Still needed: {listed}. Or answer Retry.",
                ["Retry"], lambda text: False))

        mark_target(candidates, [state.deal.target, state.deal.name])
        apply_filters(candidates, settings)
        included = [c for c in candidates if c.get("status") == "included"]
        index_used = candidates[0].get("index_used") if candidates else resolve_index(
            settings, _industry_of(profile), _safe_indices(reader))
        index_used = index_used or settings.get("default_index")
        as_of = next((c.get("as_of") for c in candidates if c.get("as_of")), None)
        ub, de = _selected_numbers(included, settings)
        option_lines = _option_lines(included, settings, profile, reader)

        peer_texts = _texts(state, "peers")
        edited = any(any(peer_edits(text)) for text in peer_texts)
        if len(included) < int(settings["min_peers"]):
            _ask(questions, self._follow(
                state, "few_peers", "comparables.selected", False,
                f"Only {len(included)} peers remain; at least {settings['min_peers']} are required. "
                "Add symbols on the peer-set question, for example +ABCD.",
                None, lambda _text: False))
        if candidates:
            _ask(questions, self._follow(
                state, "peers", "comparables.selected", False,
                _peer_text(included), None, is_approve))
        if included and not _texts(state, "beta_settings"):
            questions.append(_question(
                "beta_settings", "comparables.settings", False,
                "Beta settings in use: "
                f"{settings['default_window_years']} years, {index_used}, {settings['beta_type']}, "
                f"{settings['selection_stat']}. "
                "To change them, answer like: window=5 index=Nifty 50 beta=blume stat=mean"))
        if ub is not None and not (0.3 <= ub <= 2.0) and not _texts(state, "beta_range"):
            detail = ", ".join(
                f"{c['symbol']} {c.get('unlevered'):.3f}" for c in included if c.get("unlevered") is not None)
            questions.append(_question(
                "beta_range", "comparables.selected.unlevered_beta", False,
                f"The selected unlevered beta is {ub:.3f}, outside 0.3 to 2.0. Peers: {detail}."))
        if settings.get("unlever_tax") == "statutory" and settings.get("statutory_tax_rate") is None:
            questions.append(_question(
                "statutory_tax", "comparables.settings", True,
                "Unlevering is set to the statutory tax rate, and that rate has not been provided."))

        for candidate in included:
            lev = candidate.get("leverage") or {}
            if lev.get("stale_balance_sheet"):
                notes.append(f"{candidate['symbol']}: balance sheet is older than 15 months "
                             f"({lev.get('debt_period')}).")
                candidate["stale_balance_sheet"] = True

        blocking = any(q.blocking for q in questions)
        ready = not blocking and ub is not None and de is not None
        enough = len(included) >= int(settings["min_peers"])   # fewer: used, marked low, and the question stays open
        status = "overridden" if ready and edited else "filled" if ready else "suggested"
        reasoning = (f"{settings['selection_stat']} of {len(included)} peers; "
                     f"{settings['default_window_years']}y {settings['beta_type']} vs {index_used}")
        sources = _sources(reader, included, as_of)
        if status == "overridden":
            sources = [*sources, {"file": "consultant", "quote": "peer list edited"}]
        elif status == "filled" and not settings.get("auto_approve"):
            names = ", ".join(c["symbol"] for c in included)
            sources = [*sources, {"file": "default", "quote": f"peer list: {names}"}]
        selected = {}
        if ub is not None:
            selected["unlevered_beta"] = _val(ub, status, reasoning, sources, "medium" if enough else "low")
        if de is not None:
            selected["de"] = _val(de, status, reasoning, sources, "medium" if enough else "low")

        payload = {
            "target_profile": profile,
            "text_digest": collected["digest"],
            "industries_chosen": (profile or {}).get("industries_chosen") or prev.get("industries_chosen") or [],
            "web_search": (profile or {}).get("web_search"),
            "candidates": [_public_candidate(c) for c in candidates],
            "betas": {c["symbol"]: c.get("betas") or {} for c in candidates if c.get("betas")},
            "leverage": {c["symbol"]: c.get("leverage") or {} for c in candidates if c.get("leverage")},
            "unlevered": {c["symbol"]: c["unlevered"] for c in included if c.get("unlevered") is not None},
            "settings": settings,
            "as_of": as_of,
            "index_used": index_used,
            "selected": selected,
            "export_comparison": _comparison(export_rows, candidates, settings, index_used),
            "option_results": option_lines,
            "sources": sources,
        }
        notes.append(f"{len(included)} peers included, {len(candidates) - len(included)} excluded.")
        if ub is not None and de is not None:
            notes.append(f"Selected unlevered beta {ub:.4f}, D/E {de:.4f} ({status}).")
        return AgentResult(updates={"comparables": payload}, questions=questions, notes=notes)

    def _profile(self, ctx, collected, prev, notes) -> tuple[dict | None, bool]:
        cached = prev.get("target_profile") or {}
        if cached and not cached.get("model_failed") and prev.get("text_digest") == collected["digest"] and collected["text"]:
            return cached, False
        if not collected["text"]:
            return None, False
        try:
            data = _model(ctx, "target profile", "mapping",
                          "TASK: target profile\n\n" + collected["text"], TargetProfile)
        except Exception as exc:
            notes.append(f"Target profile was not read: {exc}")
            thin = {"description": collected["text"][:500], "service_lines": [], "customer_industries": [],
                    "delivery_model": "", "geographies": [], "keywords": [], "quotes": [],
                    "confidence": "low", "model_failed": True}
            return thin, True
        profile = data.model_dump()
        verified = documents.verify_profile(profile, collected["docs"])
        if not verified:
            notes.append("One or more description quotes were not found in the documents.")
        return profile, False

    def _universe(self, ctx, reader, screener, profile, export_rows, discover, valuation, notes, prev, digest,
                  target=""):
        candidates = []
        for symbol in _typed_symbols(ctx):
            candidates.append(_shell(symbol, _security_name(reader, symbol), "typed"))
        for row in export_rows:
            if row.get("mapped_symbol"):
                candidates.append(_shell(row["mapped_symbol"], row.get("company") or row["mapped_symbol"], "export"))
        if export_rows and not discover:
            notes.append("An uploaded peer export is the candidate list.")
            return candidates
        if not profile or profile.get("model_failed"):
            return candidates
        industries = reader.industry_values() if hasattr(reader, "industry_values") else []
        chosen = []
        if prev.get("text_digest") == digest and prev.get("industries_chosen"):
            chosen = prev["industries_chosen"]
        elif industries:
            try:
                reply = _model(ctx, "industries", "mapping", _industry_prompt(profile, industries), IndustryChoice)
                lookup = {name.casefold(): name for name in industries}
                for pick in reply.industries:
                    canonical = lookup.get(pick.name.casefold())
                    if canonical and canonical not in [c["name"] for c in chosen]:
                        chosen.append({"name": canonical, "reason": pick.reason})
                chosen = chosen[:3]
            except Exception as exc:
                notes.append(f"Industry match was not read: {exc}")
                profile["model_failed"] = True
        if profile is not None:
            profile["industries_chosen"] = chosen
        for symbol, name in self._web_peers(ctx, reader, profile, target, prev, notes):
            candidates.append(_shell(symbol, name, "web"))
        if not chosen:
            return candidates
        for row in reader.securities_in([c["name"] for c in chosen], valuation):
            candidates.append(_shell(row["symbol"], row.get("name") or row["symbol"], "industry",
                                     industry=row.get("industry") or row.get("basic_industry")))
        return candidates

    def _web_peers(self, ctx, reader, profile, target: str, prev, notes) -> list[tuple[str, str]]:
        """Listed peers found by a web search for "<target> <industry> listed peers". The web only names
        companies: each must be a security in the market data package, and then goes through the same
        description, similarity and beta steps as every other candidate. The search is made once per target and
        industry. PPA_WEB_PEERS=false keeps the target's name off the web."""
        from ppa.config import flag
        industry = ", ".join(c["name"] for c in (profile or {}).get("industries_chosen") or [])
        if profile is None or not flag("PPA_WEB_PEERS", True) or not target.strip():
            return []
        query = " ".join(f"{target.strip()} {industry} listed peers".split())
        saved = prev.get("web_search") or {}
        if saved.get("query") != query:
            saved = _searches().get(query) or {}         # another case on the same target: the same peers
        if saved.get("query") == query:
            profile["web_search"] = saved
            return [(s, n) for s, n in saved.get("peers") or []]
        found: list[tuple[str, str]] = []
        for attempt in range(2):                         # one search can name too few: ask once more for others
            ask = query if not attempt else f"{query} other than " + ", ".join(n for _, n in found)
            try:
                reply = _model(ctx, "listed peers", "mapping", f"TASK: listed peers\n\nSearch for: {ask}", WebPeers,
                               web=True)
            except Exception as exc:
                notes.append(f"Web search for listed peers was not read: {exc}")
                break
            unknown, before = [], len(found)
            for peer in reply.peers:
                # pages often leave out "Limited", which the package's names carry
                hit = reader.match_name(peer.name) or reader.match_name(f"{peer.name} Limited")
                if hit is None and peer.symbol:
                    # a symbol alone can be wrong: it counts only when its company name is close to the one given
                    from rapidfuzz import fuzz
                    by_symbol = reader.security(peer.symbol.strip().upper())
                    if by_symbol and fuzz.token_set_ratio(peer.name.lower(), (by_symbol.get("name") or "").lower()) >= 80:
                        hit = by_symbol
                if hit is None:
                    unknown.append(peer.name)
                elif hit["symbol"] not in [s for s, _ in found]:
                    found.append((hit["symbol"], hit.get("name") or peer.name))
            notes.append(f"Web search '{ask}': {len(found) - before} listed peers found"
                         + (f"; not in the market data package: {', '.join(unknown)}" if unknown else "") + ".")
            if len(found) >= ENOUGH_NAMES or not found:
                break
        if not found:
            return []
        profile["web_search"] = {"query": query, "peers": [list(f) for f in found]}
        _remember_search(profile["web_search"])
        return found

    def _describe_pages(self, candidates, screener, notes):
        for candidate in candidates:
            if candidate.get("about_excerpt") is not None or candidate.get("page_missing"):
                continue
            if is_us(candidate["symbol"]):
                # Screener covers Indian listings only. A US peer is named by the consultant.
                candidate["market"] = "US"
                candidate["about"] = candidate["about_excerpt"] = ""
                candidate["page_missing"] = False
                continue
            try:
                page = screener.company(candidate["symbol"])
            except ScreenerDown as exc:
                candidate["page_missing"] = True
                notes.append(f"{candidate['symbol']}: Screener was not reached ({exc}).")
                continue
            bits = page_bits(page)
            candidate["page"] = page
            candidate["name"] = candidate["name"] or bits.get("name") or candidate["symbol"]
            candidate["about"] = bits.get("about") or ""
            candidate["about_excerpt"] = bits.get("about_excerpt") or ""
            candidate["about_hash"] = hashlib.sha256(candidate["about"].encode("utf-8")).hexdigest()[:12]
            candidate["market_cap_cr"] = bits.get("market_cap_cr")
            candidate["rank_cap"] = bits.get("market_cap_cr") or 0
            candidate["screener_industry"] = bits.get("industry_label")
            candidate["page_missing"] = False

    def _add_industry_peers(self, candidates, screener, notes):
        ranked = [c for c in candidates if c.get("source") in ("industry", "web") and c.get("page") is not None]
        if not ranked:
            return
        largest = max(ranked, key=lambda c: c.get("market_cap_cr") or 0)
        try:
            peers = screener.industry_peers(largest["page"])
        except ScreenerDown:
            notes.append("Industry peers were not read from Screener.")
            return
        known = {c["symbol"] for c in candidates}
        for peer in peers:
            symbol = (peer.get("symbol") or "").upper()
            if not symbol or symbol in known:
                continue
            known.add(symbol)
            shell = _shell(symbol, peer.get("name") or symbol, "screener_peer")
            shell["market_cap_cr"] = peer.get("market_cap")
            shell["rank_cap"] = peer.get("market_cap") or 0
            candidates.append(shell)

    def _judge(self, ctx, candidates, profile, prev, notes):
        self._judge_failed = False
        cached = {}
        for old in prev.get("candidates") or []:
            if old.get("judgement") and old.get("about_hash"):
                cached[old["symbol"]] = old
        pending = []
        for candidate in candidates:
            if candidate.get("source") in ("typed", "export") or candidate.get("forced_out"):
                candidate["similarity"] = 5
                candidate["include"] = True
                candidate["reason"] = candidate.get("reason") or (
                    "named by the consultant" if candidate.get("source") == "typed"
                    else "listed in the uploaded peer export")
                continue
            old = cached.get(candidate["symbol"])
            if old and old.get("about_hash") == candidate.get("about_hash"):
                _copy_judgement(candidate, old["judgement"])
                continue
            if not candidate.get("about_excerpt") and candidate.get("page_missing"):
                candidate["include"] = False
                candidate["similarity"] = None
                candidate["reason"] = "no company description"
                continue
            pending.append(candidate)
        if not pending:
            return
        failed = False
        for start in range(0, len(pending), BATCH):
            batch = pending[start:start + BATCH]
            try:
                reply = _model(ctx, "similarity", "judgement", _similarity_prompt(profile, batch), PeerBatch)
            except Exception as exc:
                notes.append(f"Similarity judgement was not read: {exc}")
                failed = True
                for candidate in batch:
                    candidate["include"] = False
                    candidate["similarity"] = None
                    candidate["reason"] = "similarity was not judged"
                continue
            by_symbol = {item.symbol.strip().upper(): item for item in reply.peers}
            # a good peer must not be lost to a misquote: those whose quote is not in the text are asked once more
            def misquoted(c) -> bool:
                item = by_symbol.get(c["symbol"])
                return (item is not None and int(item.similarity) >= 3
                        and not quote_in(item.quote, c.get("about") or ""))
            again = [c for c in batch if misquoted(c)]
            if again:
                try:
                    second = _model(ctx, "similarity", "judgement", _similarity_prompt(profile, again), PeerBatch)
                    asked = {c["symbol"] for c in again}
                    by_symbol.update({i.symbol.strip().upper(): i for i in second.peers
                                      if i.symbol.strip().upper() in asked})
                except Exception as exc:
                    notes.append(f"Similarity judgement was not read: {exc}")
            for candidate in batch:
                item = by_symbol.get(candidate["symbol"])
                if item is None:
                    candidate["include"] = False
                    candidate["similarity"] = None
                    candidate["reason"] = "similarity was not judged"
                    failed = True
                    continue
                data = item.model_dump()
                if not quote_in(data.get("quote"), candidate.get("about") or ""):
                    data["verified"] = False
                    if int(data["similarity"]) >= 3:
                        # excluded for want of evidence: never shown with a reason that says it is comparable
                        data["reason"], data["include"] = "similarity was not judged", False
                    data["similarity"] = min(int(data["similarity"]), 2)
                    data["verify_note"] = "quote was not found in the about text"
                else:
                    data["verified"] = True
                _copy_judgement(candidate, data)
        if failed:
            notes.append("Some peers were left unjudged so they can be chosen by hand.")
            self._judge_failed = True

    def _follow(self, state, slug, path, blocking, text, options, settled) -> Question | None:
        rows = _chain(state.questions, _qid(slug))
        if any(q.answer and settled(q.answer) for q in rows):
            return None
        if rows and not rows[-1].answer:
            qid = rows[-1].id
        elif not rows:
            qid = _qid(slug)
        else:
            qid = _next_id(_qid(slug), rows)
        return Question(id=qid, agent=self.name, field_path=path, blocking=blocking, text=text, options=options)


def _measure(candidates, reader, screener, settings, profile, valuation, state, notes):
    """Returns a pack error string, or None. Writes betas and leverage onto each candidate."""
    indexes_available = _safe_indices(reader)
    industry = _industry_of(profile)
    plan = index_plan(settings, industry, indexes_available)
    index_used = resolve_index(settings, industry, indexes_available)
    if index_used is None:
        for label, name in plan:
            if name:
                index_used = name
                break
    years = [int(y) for y in settings["beta_windows_years"]]
    horizon = max(years) if years else int(settings["default_window_years"])
    start = window_start(valuation, horizon) - timedelta(days=7)
    index_series = {}
    as_of = None
    pack_error = None
    if index_used:
        try:
            series = reader.index_closes(index_used, start, valuation)
            as_of = trading_as_of(series, valuation) if series is not None and len(series) else None
            index_series[index_used] = series
        except PackMissing as exc:
            return str(exc)
    if as_of is None:
        notes.append(f"No trading day on or before {valuation.isoformat()} in {index_used or 'the default index'}.")
        for candidate in candidates:
            candidate["insufficient"] = True
            candidate["index_used"] = index_used
        return None
    for label, name in plan:
        if not name or name in index_series:
            continue
        try:
            index_series[name] = reader.index_closes(name, start, as_of)
        except PackMissing as exc:
            return str(exc)
    stocks = {}
    for candidate in candidates:
        candidate["as_of"] = as_of.isoformat()
        candidate["index_used"] = index_used
        if not _needs_measure(candidate, settings):
            continue
        symbol = candidate["symbol"]
        if is_us(symbol):
            _measure_us(candidate, settings, valuation, notes)
            continue
        if symbol not in stocks:
            try:
                adj = reader.closes(symbol, start, as_of, True)
                raw = reader.closes(symbol, start, as_of, False)
                masked = list(reader.masked_dates(symbol, start, as_of) or [])
            except PackMissing as exc:
                return str(exc)
            stocks[symbol] = (adj, raw, masked)
        adj, raw, masked = stocks[symbol]
        betas = {}
        if adj is not None:
            stock = mark_masked(adj, masked)
            for span in years:
                for label, name in plan:
                    key = beta_key(span, name or label)
                    if not name or index_series.get(name) is None or len(index_series[name]) == 0:
                        betas[key] = {"unavailable": True, "insufficient": True, "raw": None, "blume": None,
                                      "weeks": 0, "zero_share": None, "r2": None}
                        continue
                    betas[key] = weekly_beta(stock, index_series[name], as_of, span).as_dict()
        candidate["betas"] = betas
        chosen = betas.get(beta_key(int(settings["default_window_years"]), index_used)) or {}
        if settings.get("beta_type") == "blume":
            candidate["levered"] = chosen.get("blume")
        else:
            candidate["levered"] = chosen.get("raw")
        candidate["weeks"] = chosen.get("weeks")
        candidate["r2"] = chosen.get("r2")
        candidate["zero_share"] = chosen.get("zero_share")
        candidate["insufficient"] = bool(chosen.get("insufficient") or chosen.get("unavailable")
                                         or candidate.get("levered") is None)
        close_raw, _day = price_on(raw, as_of)
        close_adj, _day = price_on(adj, as_of)
        latest_adj, _day = price_on(adj, date(9999, 1, 1)) if adj is not None else (None, None)
        page = candidate.get("page")
        shares = None
        split = False
        if hasattr(reader, "shares"):
            shares = reader.shares(symbol, valuation)
        if page is not None and shares is None and hasattr(reader, "actions_between"):
            equity_end = None
            split = False
        breakdown = None
        if page is not None and not settings.get("debt_includes_leases", True):
            period = None
            try:
                from ppa.agents.comparables.compute import latest_column, _row, _tables
                brow = _row(_tables(page).get("balance-sheet"), ("Borrowings", "Borrowing"))
                picked = latest_column(brow, valuation)
                period = picked[0] if picked else None
            except Exception:
                period = None
            if period:
                try:
                    breakdown = screener.borrowings_breakdown(page, period)
                except ScreenerDown:
                    breakdown = None
        if page is not None:
            lev = point_leverage(
                page, valuation, close_raw, close_adj, latest_adj, shares, split, settings, breakdown)
            if lev.get("stale_balance_sheet") and lev.get("debt_basis") == "consolidated":
                # a company that stopped publishing group accounts: its own accounts are the current ones
                try:
                    own = point_leverage(screener.company(symbol, consolidated=False), valuation, close_raw,
                                         close_adj, latest_adj, shares, split, settings, None)
                except Exception as exc:
                    own = {}
                    notes.append(f"{symbol}: standalone accounts could not be read ({type(exc).__name__}).")
                if own.get("debt_period_end") and own["debt_period_end"] > (lev.get("debt_period_end") or ""):
                    lev = own
            if (lev.get("shares_source") == "equity capital / face value" and shares is None
                    and hasattr(reader, "actions_between")):
                end = ymd(lev.get("debt_period_end"))
                if end and reader.actions_between(symbol, end, date.today()):
                    lev["corporate_action_note"] = (
                        "split or bonus between the balance-sheet date and today; face value is today's")
            if settings.get("de_basis") == "window_average" and state.deal.fiscal_year_end:
                averaged = _window_de(page, as_of, int(settings["default_window_years"]),
                                       state.deal.fiscal_year_end, raw, reader, symbol, settings)
                if averaged is not None:
                    lev["de"] = averaged
                    lev["de_basis_note"] = "window_average"
            elif settings.get("de_basis") == "window_average":
                notes.append("Fiscal year-end is not set, so D/E is the valuation-date figure.")
        else:
            lev = {"debt_cr": None, "market_cap_cr": None, "de": None, "tax": None, "tax_source": "missing",
                   "unit": "INR_crore", "debt_basis": None, "stale_balance_sheet": False}
        candidate["leverage"] = lev
        candidate["de"] = lev.get("de")
        candidate["tax"] = lev.get("tax")
        candidate["tax_source"] = lev.get("tax_source")
    measured = [c for c in candidates if c.get("leverage")]
    if settings.get("unlever_tax") != "statutory":
        fill_missing_tax([c["leverage"] for c in measured])
        for candidate in measured:
            candidate["tax"] = candidate["leverage"].get("tax")
            candidate["tax_source"] = candidate["leverage"].get("tax_source")
    for candidate in measured:
        _attach(candidate, settings)
        candidate["leverage"]["tax"] = candidate.get("tax")
        candidate["leverage"]["tax_source"] = candidate.get("tax_source")
    return pack_error


def _measure_us(candidate, settings, valuation, notes):
    """Weekly betas against the US index and D/E from EDGAR, for a peer typed as US:SYMBOL."""
    from ppa.market import us_filings, us_prices
    ticker = us_ticker(candidate["symbol"])
    index = str(settings.get("us_index") or "SP500").upper()
    years = [int(y) for y in settings["beta_windows_years"]]
    candidate["market"] = "US"
    candidate["index_used"] = index
    candidate["betas"] = {}
    lev = {"debt_cr": None, "market_cap_cr": None, "de": None, "tax": None, "tax_source": "missing",
           "unit": "USD", "debt_basis": "EDGAR", "stale_balance_sheet": False}
    try:
        report = us_prices.weekly_betas([ticker], index, valuation, years, include_returns=False)
        row = report["symbols"][0]
        candidate["betas"] = {beta_key(int(span), index): result for span, result in row["windows"].items()}
        candidate["price_source"] = row.get("price_source")
        candidate["as_of"] = report.get("as_of") or candidate.get("as_of")
    except Exception as exc:                     # network, unknown ticker, short history
        notes.append(f"{candidate['symbol']}: US prices were not read ({exc}).")
    try:
        found = us_filings.company_leverage(ticker, valuation)
        lev.update({
            "de": found.get("de"), "debt_usd": found.get("debt"), "market_cap_usd": found.get("market_equity"),
            "filing": found.get("filing"), "debt_tags": found.get("tags_summed"), "entity": found.get("entity"),
        })
    except Exception as exc:
        notes.append(f"{candidate['symbol']}: EDGAR leverage was not read ({exc}).")
    tax = settings.get("us_unlever_tax")
    if tax is not None:
        lev["tax"] = float(tax)
        lev["tax_source"] = "US federal statutory rate (config us_unlever_tax)"
    chosen = candidate["betas"].get(beta_key(int(settings["default_window_years"]), index)) or {}
    candidate["levered"] = chosen.get("blume") if settings.get("beta_type") == "blume" else chosen.get("raw")
    candidate["weeks"] = chosen.get("weeks")
    candidate["r2"] = chosen.get("r2")
    candidate["zero_share"] = chosen.get("zero_share")
    candidate["insufficient"] = bool(chosen.get("insufficient") or chosen.get("unavailable")
                                     or candidate.get("levered") is None)
    candidate["leverage"] = lev
    candidate["de"] = lev.get("de")
    candidate["tax"] = lev.get("tax")
    candidate["tax_source"] = lev.get("tax_source")


def _window_de(page, as_of, years, mmdd, raw_series, reader, symbol, settings):
    try:
        month, day = (int(part) for part in str(mmdd).split("-"))
    except ValueError:
        return None
    start = window_start(as_of, years)
    ratios = []
    for year in range(start.year - 1, as_of.year + 1):
        try:
            end = date(year, month, day)
        except ValueError:
            continue
        if not (start < end <= as_of):
            continue
        close_raw, _d = price_on(raw_series, end)
        shares = reader.shares(symbol, end) if hasattr(reader, "shares") else None
        row = point_leverage(page, end, close_raw, close_raw, close_raw, shares, False, settings, None)
        if row.get("de") is not None and row.get("shares_source") != "approximate":
            ratios.append(row["de"])
    if not ratios:
        return None
    return sum(ratios) / len(ratios)


def _attach(candidate, settings):
    from ppa.agents.comparables.compute import attach_unlevered
    attach_unlevered(candidate, settings)
    if candidate.get("leverage") is not None and settings.get("unlever_tax") == "statutory":
        candidate["leverage"]["tax"] = candidate.get("tax")
        candidate["leverage"]["tax_source"] = candidate.get("tax_source")


def _needs_measure(candidate, settings) -> bool:
    if candidate.get("forced_out"):
        return False
    if candidate.get("source") in ("typed", "export"):
        return True
    similarity = candidate.get("similarity")
    return similarity is not None and similarity >= int(settings["min_similarity"]) and candidate.get("include") is not False


def _apply_edits(candidates, answers, reader):
    for text in answers:
        adds, drops = peer_edits(text)
        for symbol in adds:
            found = next((c for c in candidates if c["symbol"] == symbol), None)
            if found is None:
                found = _shell(symbol, _security_name(reader, symbol), "typed")
                candidates.append(found)
            found["source"] = "typed"
            found["forced_out"] = False
            found["include"] = True
            found["similarity"] = 5
            found["reason"] = "named by the consultant"
        for symbol in drops:
            for candidate in candidates:
                if candidate["symbol"] == symbol:
                    candidate["forced_out"] = True


def _shell(symbol: str, name: str, source: str, industry: str | None = None) -> dict:
    return {
        "symbol": symbol, "name": name or symbol, "source": source, "industry": industry,
        "include": source in ("typed", "export"),
        "similarity": 5 if source in ("typed", "export") else None,
        "reason": "named by the consultant" if source == "typed" else (
            "listed in the uploaded peer export" if source == "export" else None),
        "forced_out": False, "rank_cap": 0,
    }


def _copy_judgement(candidate, data: dict) -> None:
    candidate["judgement"] = data
    raw = data.get("similarity")
    try:
        candidate["similarity"] = int(raw) if raw is not None else None
    except (TypeError, ValueError):
        candidate["similarity"] = None
    candidate["include"] = data.get("include")
    candidate["reason"] = data.get("reason")


def _public_candidate(candidate: dict) -> dict:
    display = None
    if candidate.get("status") == "included":
        lev = candidate.get("leverage") or {}
        display = {
            "similarity": candidate.get("similarity"),
            "levered": candidate.get("levered"),
            "weeks": candidate.get("weeks"),
            "r2": candidate.get("r2"),
            "debt_cr": lev.get("debt_cr"),
            "equity_cr": lev.get("market_cap_cr"),
            "de": candidate.get("de"),
            "tax": candidate.get("tax"),
            "unlevered": candidate.get("unlevered"),
            "debt_basis": lev.get("debt_basis"),
            "balance_sheet": lev.get("debt_period_end"),
        }
    return {
        "symbol": candidate.get("symbol"),
        "name": candidate.get("name"),
        "source": candidate.get("source"),
        "industry": candidate.get("industry") or candidate.get("screener_industry"),
        "about_excerpt": candidate.get("about_excerpt"),
        "about_hash": candidate.get("about_hash"),
        "judgement": candidate.get("judgement"),
        "market_cap_cr": candidate.get("market_cap_cr"),
        "rank_cap": candidate.get("rank_cap") or 0,
        "status": candidate.get("status"),
        "exclusion_reason": candidate.get("exclusion_reason"),
        "similarity": candidate.get("similarity"),
        "include": candidate.get("include"),
        "reason": candidate.get("reason"),
        "display": display,
        "stale_balance_sheet": bool((candidate.get("leverage") or {}).get("stale_balance_sheet")),
    }


def _selected_numbers(included, settings):
    betas = [c.get("unlevered") for c in included]
    des = [c.get("de") for c in included]
    stat = settings.get("selection_stat") or "median"
    return selection_stat(betas, stat), selection_stat(des, stat)


def _option_lines(included, settings, profile, reader) -> list[str]:
    if not included:
        return []
    plan = index_plan(settings, _industry_of(profile), _safe_indices(reader))
    lines = []
    for span in settings["beta_windows_years"]:
        for label, name in plan:
            if not name:
                lines.append(f"{span}y {label}: unavailable")
                continue
            key = beta_key(int(span), name)
            for kind in ("raw", "blume"):
                values = []
                for candidate in included:
                    row = (candidate.get("betas") or {}).get(key) or {}
                    beta = row.get(kind)
                    de = candidate.get("de")
                    tax = candidate.get("tax")
                    if beta is None or de is None or tax is None:
                        continue
                    from ppa.market.beta import unlever
                    values.append(unlever(beta, de, tax))
                if values:
                    lines.append(
                        f"{span}y {name} {kind}: median {selection_stat(values, 'median'):.3f}, "
                        f"mean {selection_stat(values, 'mean'):.3f}")
                else:
                    lines.append(f"{span}y {name} {kind}: not enough peers")
    des = [c.get("de") for c in included if c.get("de") is not None]
    if des:
        lines.append(f"D/E: median {selection_stat(des, 'median'):.3f}, mean {selection_stat(des, 'mean'):.3f}")
    return lines


def _peer_text(included) -> str:
    """The set in use, by symbol only. Betas and reasons are in the results table; the companies looked at and
    left out, with why, are in the workbook."""
    return (f"Included peers: {', '.join(c['symbol'] for c in included)}. "
            "Answer Approve to use this set, or add and remove symbols, for example +ABCD -WXYZ.")


def _comparison(export_rows, candidates, settings, index_used) -> list[dict]:
    by_symbol = {c["symbol"]: c for c in candidates}
    out = []
    indexes = [index_used] if index_used else []
    for row in export_rows:
        symbol = row.get("mapped_symbol")
        years, index = closest_window(str(row.get("beta_basis") or ""), settings, indexes)
        ours = by_symbol.get(symbol) if symbol else None
        our_beta = None
        if ours:
            our_beta = ((ours.get("betas") or {}).get(beta_key(years, index)) or {}).get("raw")
        our_de = ours.get("de") if ours else None
        export_beta = _num(row.get("levered_beta"))
        export_de = _num(row.get("de"))
        out.append({
            "symbol": symbol,
            "file": row.get("file"),
            "match": row.get("match"),
            "export_beta": export_beta,
            "our_beta": our_beta,
            "export_de": export_de,
            "our_de": our_de,
            "beta_diff": None if export_beta is None or our_beta is None else our_beta - export_beta,
            "de_diff": None if export_de is None or our_de is None else our_de - export_de,
            "basis": f"{years}y {index}",
        })
    return out


def _sources(reader, included, as_of) -> list[dict]:
    label = reader.pack_label() if hasattr(reader, "pack_label") else "pack.sqlite"
    out = [{"file": label, "quote": f"weekly closes through {as_of or 'the valuation date'}"}]
    for candidate in included:
        out.append({"file": f"screener/{candidate['symbol']}", "quote": candidate["symbol"]})
    return out


def _searches() -> dict:
    from ppa import config
    path = config.DATA_DIR / "peer_searches.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _remember_search(search: dict) -> None:
    from ppa import config
    path = config.DATA_DIR / "peer_searches.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**_searches(), search["query"]: search}, indent=1, ensure_ascii=False), encoding="utf-8")


def _val(number, status, reasoning, sources, confidence="medium") -> dict:
    return {
        "value": number, "unit": "x", "status": status, "confidence": confidence,
        "set_by": NAME, "reasoning": reasoning, "sources": sources,
    }


def _read_exports(state, ctx, reader, notes) -> list[dict]:
    rows = []
    for record in state.files:
        if "market_data" not in record.uses:
            continue
        path = ctx.inputs.path(record.name)
        if not path.exists():
            continue
        parsed = read_peer_export(path)
        if not parsed:
            continue
        for row in parsed:
            symbol, how = _map_export(row, reader)
            row["mapped_symbol"] = symbol
            row["match"] = how
            row["file"] = record.original_name
            if symbol is None:
                notes.append(f"{record.original_name}: {row.get('company') or row.get('ticker')} was not matched.")
            rows.append(row)
    return rows


def _map_export(row, reader) -> tuple[str | None, str]:
    isin = str(row.get("isin") or "").replace(" ", "").upper()
    if isin and isin not in {"NONE", "NAN"} and hasattr(reader, "by_isin"):
        hit = reader.by_isin(isin)
        if hit and hit.get("symbol"):
            return hit["symbol"], "isin"
    ticker = row.get("ticker_clean") or ""
    if ticker and hasattr(reader, "security"):
        hit = reader.security(ticker)
        if hit and hit.get("symbol"):
            return hit["symbol"], "ticker"
    name = row.get("company")
    if name and hasattr(reader, "match_name"):
        hit = reader.match_name(str(name))
        if hit and hit.get("symbol"):
            return hit["symbol"], "name"
    if ticker:
        return ticker, "ticker"
    return None, "unmatched"


def _typed_symbols(ctx) -> list[str]:
    raw = (ctx.options or {}).get("peers") or ""
    if isinstance(raw, (list, tuple)):
        parts = [str(item) for item in raw]
    else:
        parts = str(raw).split(",")
    return [part.strip().upper() for part in parts if part.strip()]


def _security_name(reader, symbol: str) -> str:
    if not hasattr(reader, "security"):
        return symbol
    hit = reader.security(symbol)
    if hit and hit.get("name"):
        return hit["name"]
    return symbol


def _industry_of(profile) -> str | None:
    if not profile:
        return None
    chosen = profile.get("industries_chosen") or []
    if chosen:
        return chosen[0].get("name")
    lines = profile.get("service_lines") or []
    return lines[0] if lines else None


def _safe_indices(reader):
    if not hasattr(reader, "available_indices"):
        return None
    try:
        return reader.available_indices()
    except PackMissing:
        return None


def _industry_prompt(profile, industries: list[str]) -> str:
    lines = ["TASK: industries", "", "Closed list:"]
    lines.extend(f"- {name}" for name in industries)
    lines.append("")
    lines.append("Target: " + (profile.get("description") or ""))
    return "\n".join(lines)


def _similarity_prompt(profile, batch: list[dict]) -> str:
    lines = ["TASK: similarity", "", "Target: " + ((profile or {}).get("description") or ""), ""]
    for candidate in batch:
        lines.append(
            f"SYMBOL {candidate['symbol']} | {candidate.get('name') or ''} | {candidate.get('industry') or ''}\n"
            f"{candidate.get('about_excerpt') or ''}")
    return "\n".join(lines)


def _model(ctx, purpose, role, content, schema, web=False):
    from ppa.llm.provider import LLMError, LLMRequest
    if ctx.llm is None:
        raise LLMError("no model is configured")
    result = ctx.llm.complete(LLMRequest(
        agent=NAME, purpose=purpose, role=role, system_prompt_file=PROMPT,
        user_content=content, schema=schema, web=web,
        cwd=ctx.llm_dir(NAME, re.sub(r"[^A-Za-z0-9]+", "_", purpose)[:40])))
    return result.data


def _texts(state, slug: str) -> list[str]:
    return [q.answer for q in _chain(state.questions, _qid(slug)) if q.answer]


def _chain(questions, prefix: str) -> list:
    rows = [q for q in questions if q.id == prefix or q.id.startswith(prefix + ":")]
    def rank(question):
        if question.id == prefix:
            return 1
        tail = question.id[len(prefix) + 1:]
        try:
            return int(tail)
        except ValueError:
            return 0
    return sorted(rows, key=rank)


def _next_id(prefix: str, rows: list) -> str:
    last = rows[-1].id
    number = 1 if last == prefix else int(last.rsplit(":", 1)[-1])
    return f"{prefix}:{number + 1}"


def _screener_settled(state, missing, manual) -> bool:
    if not missing:
        return True
    if all(symbol in manual for symbol in missing):
        return True
    rows = _chain(state.questions, _qid("screener"))
    return bool(rows) and not rows[-1].answer and False


def _ask(questions: list, question: Question | None) -> None:
    if question is not None:
        questions.append(question)


def _question(slug, path, blocking, text, options=None) -> Question:
    return Question(id=_qid(slug), agent=NAME, field_path=path, blocking=blocking, text=text, options=options)


def _parse_date(value) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.replace(",", "").replace("%", "").strip()
        if not value:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number):
        return None
    return number
