"""Customer-name normalisation and duplicate candidates (Customer Attrition & CR agent).

Plain Python, no model call. Evidence is computed here; the agent decides what to do with it:

  * the same compact key (case, punctuation, '&'/'and', M/s, legal suffixes, common abbreviations and
    spacing removed: "Pharma Chem" = "Pharmachem")             -> merged automatically (auto_exact)
  * the same name apart from a branch or location suffix ("X Ltd", "X Ltd - Pune", "X Ltd (Chennai Unit)")
                                                               -> merged automatically (auto_location)
  * score >= SUGGEST, or the same identifier                   -> suggested to the consultant, no model
  * genuinely ambiguous (score in [REVIEW, SUGGEST), a revenue handover between names sharing their first
    word, one name the initials of the other)                  -> model judgement, cached per client; a
                                                                  "same" answer only becomes a suggestion
  * both names billed in the same years and one carries a whole word the other lacks ("Steel" vs "Steel
    Tubes"): two live customers                                -> not offered (no model call)
  * below REVIEW, or excluded                                  -> ignored

Exclusions (never merged or suggested, whatever the score):
  * the names differ by a country / region token (India vs UK, one side "India" only), or
  * by a country company form (GmbH, AG, Inc) or a group-entity token (holdings, group, subsidiary):
    parent and subsidiary stay separate.

Score = name similarity (the better of token-sort ratio and the ratio of the space-free keys, difflib)
  + handover bonus - overlap penalty + identifier bonus.
  * handover: one name's revenue stops in the year the other's starts, and the new name's first year is
    within 30% of the old name's last year (a renamed customer).
  * overlap: both names above the threshold in two or more of the same years.
  * identifier: the same tax identifier or customer code, where the file has such a column.

Blocking: pairs are scored only within blocks sharing the first normalised token, its first three letters,
its letters sorted, the longest token, the initials of the name, the sorted token set, or an identifier. 200 customers give well under a second.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from itertools import combinations

SUGGEST = 0.92
REVIEW = 0.75
HANDOVER_BONUS = 0.15
OVERLAP_PENALTY = 0.10
ID_BONUS = 0.20
HANDOVER_MIN_SIM = 0.45        # a handover between names sharing a first word, this alike, goes to the model

# Suffixes that only restate the company form: dropped from the end of a name ("Pvt Ltd", "Limited", "Co").
LEGAL = {"private", "pvt", "limited", "ltd", "co", "company", "corp", "corporation"}
# Suffixes that name a company form of a particular country: kept, because "Bosch GmbH" and "Bosch Ltd" are a
# parent and its foreign subsidiary. Two names differing by one of these are never merged or suggested.
JURIS = {"inc": "inc", "incorporated": "inc", "llc": "llc", "gmbh": "gmbh", "ag": "ag", "plc": "plc", "sa": "sa",
         "bv": "bv", "nv": "nv", "pte": "pte", "pty": "pty", "kk": "kk", "srl": "srl", "spa": "spa", "sarl": "sarl",
         "bhd": "bhd", "sdn": "sdn", "ab": "ab", "oy": "oy"}
# tokens that name a different legal entity of the same group: never merged, never suggested
GEO = {"india", "indian", "uk", "usa", "us", "america", "americas", "europe", "european", "emea", "apac",
       "asia", "asiapac", "singapore", "uae", "dubai", "germany", "deutschland", "japan", "china", "australia",
       "canada", "france", "netherlands", "mena", "africa", "lanka", "bangladesh", "nepal", "global", "intl",
       "international", "middle", "east", "north", "south", "west"}
GROUP = {"holdings", "holding", "group", "grp", "subsidiary", "parent"}
CITIES = {"mumbai", "bombay", "delhi", "newdelhi", "noida", "gurgaon", "gurugram", "bangalore", "bengaluru",
          "chennai", "madras", "pune", "hyderabad", "secunderabad", "kolkata", "calcutta", "ahmedabad", "surat",
          "vadodara", "baroda", "jaipur", "lucknow", "kanpur", "nagpur", "indore", "bhopal", "coimbatore",
          "kochi", "cochin", "trivandrum", "thiruvananthapuram", "mysore", "mysuru", "vizag", "visakhapatnam",
          "chandigarh", "ludhiana", "goa", "nashik", "aurangabad", "rajkot", "london", "manchester", "newyork",
          "chicago", "dallas", "houston", "boston", "toronto", "sydney", "melbourne", "tokyo", "shanghai",
          "frankfurt", "paris", "amsterdam", "riyadh", "doha"}
_MULTI = [(r"\bnew\s+delhi\b", "newdelhi"), (r"\bnew\s+york\b", "newyork"), (r"\bsri\s+lanka\b", "lanka"),
          (r"\bm\s*/\s*s\b\.?", " "), (r"\bmessrs\b\.?", " "), (r"\bint'?l\b\.?", " international ")]
# common written abbreviations, expanded so both spellings give one key
ABBREV = {"intl": "international", "mfg": "manufacturing", "mfrs": "manufacturers", "engg": "engineering",
          "inds": "industries", "bros": "brothers", "corpn": "corporation", "svcs": "services", "natl": "national",
          "mgmt": "management", "assocs": "associates"}
# company forms kept in the key because they can mark a different entity ("X LLP" vs "X Pvt Ltd"); the
# same name with and without one is offered to the consultant, never merged automatically
FORM_KEPT = {"llp"}
# words that make a trailing segment a different legal person or a different trading party, never a branch
ENTITY_WORDS = {"huf", "trust", "distributor", "distributors", "dealer", "dealers", "agent", "agents", "agency",
                "franchise", "franchisee", "proprietor", "partnership", "llp", "society", "foundation", "estate"}
# words that mark a trailing segment as a branch or site of the same customer
BRANCH_WORDS = {"branch", "unit", "plant", "office", "division", "depot", "site", "factory", "godown", "warehouse",
                "zone", "zonal", "regional", "hq", "outlet"}
_SEP = re.compile(r"^(?P<base>.*?\S)\s*(?:(?:\s[-–—]\s*|[-–—]\s+|,\s*|/\s*)(?P<seg>[^()\-–—,/]+?)|\((?P<par>[^()]+)\))\s*\.?$")


def tokens(name: str) -> list[str]:
    """Lower case, '&' -> 'and', M/s dropped, punctuation stripped, legal suffixes and 'the' dropped."""
    s = (name or "").lower().replace("&", " and ")
    for pat, rep in _MULTI:
        s = re.sub(pat, rep, s)
    s = re.sub(r"[^\w\s]", " ", s)
    toks = [ABBREV.get(t, t) for t in s.split() if t and t != "the"]
    toks = [u for t in toks for u in t.split()]
    # company-form words only at the end of the name, or followed only by a place ("Mills Ltd (Chennai)"),
    # never inside it ("Acme Private Equity" keeps "private"); country forms (GmbH, AG, Inc, SA) stay as tokens,
    # normalised ("incorporated" -> "inc")
    place = CITIES | GEO
    out: list[str] = []
    for i, t in enumerate(toks):
        if i > 0 and (t in LEGAL or t in JURIS) and all(u in LEGAL or u in JURIS or u in place for u in toks[i + 1:]):
            if t in JURIS:
                out.append(JURIS[t])
            continue
        out.append(t)
    return out


def normalise(name: str) -> str:
    return " ".join(tokens(name))


def compact(key: str) -> str:
    """The key without spaces: "pharma chem" and "pharmachem" are one name written two ways."""
    return key.replace(" ", "")


# countries and regions a customer name can end with ("X (UK)", "X India"); not words such as Global or North
_COUNTRY = GEO - {"global", "intl", "international", "middle", "east", "north", "south", "west"} | {
    "italy", "spain", "portugal", "belgium", "switzerland", "austria", "sweden", "norway", "denmark", "finland",
    "poland", "czechia", "hungary", "romania", "greece", "turkey", "ireland", "scotland", "russia", "ukraine",
    "israel", "egypt", "kenya", "nigeria", "ghana", "tanzania", "uganda", "ethiopia", "morocco", "saudi", "ksa",
    "qatar", "kuwait", "oman", "bahrain", "jordan", "pakistan", "bhutan", "maldives", "myanmar", "thailand",
    "malaysia", "indonesia", "vietnam", "philippines", "taiwan", "korea", "mexico", "brazil", "argentina", "chile",
    "colombia", "peru", "zealand"}
# a two-letter country code, only when it is set off at the end: "X (BD)", "X - SG"
_CODE_END = re.compile(r"\s*(?:\(\s*[A-Z]{2}\s*\)|\s[-–—]\s*[A-Z]{2})\s*$")
# whole names that mean "everyone else", written differently from year to year
_BUCKET = {"other", "others", "sundry", "sundries", "misc", "miscellaneous", "unassigned", "unallocated",
           "other customers", "others customers", "all other", "all others", "sundry customers", "sundry debtors"}
# a label that names no customer of its own but says whose revenue it now is: "(acquired - see X)"
_POINTER = re.compile(r"^\W*(?:acquired|merged|amalgamated|taken over|now)\b.*?\b(?:see|by|into|with|part of)\s+(.+)$",
                      re.I)


def stem(name: str) -> str:
    """The name without its company form or country at the end: "X Ltd", "X (UK)" and "X GmbH" give "x"."""
    cut = _CODE_END.sub("", str(name or ""))
    toks = tokens(cut) or tokens(name)
    drop = _COUNTRY | set(JURIS.values())
    while len(toks) > 1 and toks[-1] in drop:
        toks.pop()
    s = " ".join(toks)
    return "others" if s in _BUCKET else s


def points_to(name: str) -> str | None:
    m = _POINTER.match(re.sub(r"\s+", " ", str(name or "")).strip())
    return m.group(1).strip(" .)]") if m else None


def same_over_time(labels: list[tuple[str, dict[int, float]]]) -> dict[str, str]:
    """{label: key} for customers whose name changes between years only in company form or country, and whose
    variants are never billed in the same year ("X Ltd" to FY23, "X (UK)" from FY24). Variants billed in the
    same year are separate companies and stay apart. A pointer label takes the key of the name it points to."""
    groups: dict[str, dict[str, set[int]]] = {}
    names_of: dict[str, set[str]] = {}
    for label, values in labels:
        if points_to(label):
            continue
        s = compact(stem(label))
        if not s:
            continue
        years = groups.setdefault(s, {}).setdefault(compact(normalise(label)), set())
        years |= {y for y, v in values.items() if v}
        names_of.setdefault(s, set()).add(label)
    out: dict[str, str] = {}
    for s, variants in groups.items():
        sets_ = list(variants.values())
        if len(variants) > 1 and sum(map(len, sets_)) == len(set().union(*sets_)):
            for label in names_of[s]:
                out[label] = stem(label)
    for label, _ in labels:
        target = points_to(label)
        s = compact(stem(target)) if target else ""
        if s in groups and (len(groups[s]) == 1 or any(n in out for n in names_of[s])):
            first = sorted(names_of[s])[0]
            out[label] = out.get(first) or normalise(first)
    return out


def initials(key: str) -> str:
    return "".join(t[0] for t in key.split() if t not in ("and", "of", "for"))


def _place_segment(seg: str) -> bool | None:
    """True when a trailing segment names a place or a site; None when it is unknown; False when it names a
    country, region, company form or group entity (a different legal entity, never a branch)."""
    toks = re.sub(r"[^\w\s]", " ", seg.lower()).split()
    if not toks or any(t.isdigit() for t in toks):
        return None
    if set(toks) & (GEO | GROUP | set(JURIS) | LEGAL | ENTITY_WORDS):
        return False
    if all(t in CITIES or t in BRANCH_WORDS for t in toks) or (set(toks) & BRANCH_WORDS):
        return True
    return None


def location_split(name: str) -> tuple[str, str] | None:
    """(base name, location) when `name` is a customer name followed by a branch or location: a trailing
    segment after a dash, comma, slash or in brackets made of known city or site words ("X Ltd - Pune",
    "X Ltd (Chennai Unit)"), or a known city as the last word ("Acme Hotels Hyderabad"). A segment naming a
    country, a company form, a group entity or another kind of party (HUF, trust, dealer) is not a location.
    The agent merges on this only when the base is itself a customer name (see `separated`)."""
    raw = re.sub(r"\s+", " ", str(name or "")).strip()
    m = _SEP.match(raw)
    if m:
        seg = (m.group("seg") or m.group("par") or "").strip()
        kind = _place_segment(seg)
        if kind and tokens(m.group("base")):
            return m.group("base").strip(), seg
        if kind is False:
            return None
    toks = tokens(raw)
    if len(toks) >= 2 and toks[-1] in CITIES:
        words = raw.split()
        for i in range(len(words) - 1, 0, -1):          # cut the raw name before its last city word
            if re.sub(r"[^\w]", "", words[i].lower()) in CITIES:
                base = " ".join(words[:i]).rstrip(" ,-–—(")
                if tokens(base):
                    return base, words[i]
                break
    return None


def separated(name: str) -> bool:
    """The location is set off by a dash, comma, slash or brackets (not just a last word)."""
    return bool(_SEP.match(re.sub(r"\s+", " ", str(name or "")).strip()))


def _ratio(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b, autojunk=False).ratio()


def token_sort_ratio(a: list[str], b: list[str]) -> float:
    return _ratio(" ".join(sorted(a)), " ".join(sorted(b)))


@dataclass
class Entity:
    """One distinct customer label after exact-key grouping: what the scorer compares."""
    key: str
    names: list[str]                        # raw names carrying this key, file order
    values: dict[int, float]                # year -> revenue (summed over the raw rows)
    ident: str | None = None                # tax identifier / customer code if the file has one


@dataclass
class Pair:
    a: str                                  # normalised keys, a < b
    b: str
    score: float
    sim: float
    reasons: list[str] = field(default_factory=list)
    band: str = "ignore"                    # suggest | review | ignore | excluded


def exclusion(ta: list[str], tb: list[str]) -> str | None:
    sa, sb = set(ta), set(tb)
    geo = (sa ^ sb) & GEO
    if geo:
        return "different country or region (" + ", ".join(sorted(geo)) + ")"
    jur = (sa ^ sb) & set(JURIS.values())
    if jur:
        return "different company form (" + ", ".join(sorted(jur)) + "): separate legal entities"
    grp = (sa ^ sb) & GROUP
    if grp:
        return "group entity (" + ", ".join(sorted(grp)) + "): parent and subsidiary stay separate"
    return None


def handover(va: dict[int, float], vb: dict[int, float], threshold: float = 0.0) -> bool:
    """One name stops in the year the other starts, at a similar level (+-30%)."""
    def span(v):
        ys = sorted(y for y, x in v.items() if x is not None and x > threshold)
        return (ys[0], ys[-1]) if ys else None
    sa, sb = span(va), span(vb)
    if not sa or not sb:
        return False
    for (old, o), (new, n) in (((sa, va), (sb, vb)), ((sb, vb), (sa, va))):
        if new[0] == old[1] + 1:
            last, first = o[old[1]], n[new[0]]
            if last > 0 and abs(first - last) <= 0.30 * last:
                return True
    return False


def overlap_years(va: dict[int, float], vb: dict[int, float], threshold: float = 0.0) -> int:
    return sum(1 for y in va if (va.get(y) or 0) > threshold and (vb.get(y) or 0) > threshold)


def _word_gap(ta: list[str], tb: list[str]) -> list[str]:
    """Words on one side with no close spelling on the other (a distinguishing word, not a typo)."""
    out = []
    for x, y in ((ta, tb), (tb, ta)):
        for t in set(x) - set(y):
            if t in ("and",) or (len(t) <= 2):
                continue
            if not any(_ratio(t, u) >= 0.75 or t.startswith(u) or u.startswith(t) for u in y):
                out.append(t)
    return out


def score_pair(ea: Entity, eb: Entity, threshold: float = 0.0) -> Pair:
    ta, tb = ea.key.split(), eb.key.split()
    a, b = sorted((ea.key, eb.key))
    excl = exclusion(ta, tb)
    if excl:
        return Pair(a, b, 0.0, 0.0, [excl], "excluded")
    reasons = []
    sim = max(token_sort_ratio(ta, tb), _ratio(compact(ea.key), compact(eb.key))) if (ta and tb) else 0.0
    score = sim
    same_id = bool(ea.ident and eb.ident and ea.ident.strip().lower() == eb.ident.strip().lower())
    if same_id:
        score += ID_BONUS
        reasons.append("same identifier")
    hand = handover(ea.values, eb.values, threshold)
    overlap = overlap_years(ea.values, eb.values, threshold)
    if hand:
        score += HANDOVER_BONUS
        reasons.append("revenue moves from one name to the other")
    elif sim < 1.0 and overlap >= 2:
        score -= OVERLAP_PENALTY
        reasons.append("both names have revenue in the same years")
    score = round(min(score, 1.0), 4)
    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    initial = len(short) == 1 and len(long_) >= 2 and 2 <= len(short[0]) <= 6 and short[0] == initials(" ".join(long_))
    if initial:
        reasons.append("one name is the initials of the other")
    gap = _word_gap(ta, tb)
    form_only = bool(set(ta) ^ set(tb)) and (set(ta) ^ set(tb)) <= FORM_KEPT
    if form_only:
        reasons.append("the same name with and without a company form (" + ", ".join(sorted(set(ta) ^ set(tb))) + ")")
    if same_id or score >= SUGGEST or form_only:
        band = "suggest"
    elif not hand and overlap >= 2 and gap and not initial:
        band = "ignore"
        reasons.append("a different word (" + ", ".join(sorted(gap)) + ") and both names billed in the same years")
    elif score >= REVIEW or initial or (hand and ta[0] == tb[0] and sim >= HANDOVER_MIN_SIM):
        band = "review"
    else:
        band = "ignore"
    return Pair(a, b, score, round(sim, 4), reasons, band)


# words that say what a business does, not which business it is: two names sharing only these are not alike
TRADE = {"laboratories", "laboratory", "labs", "lab", "life", "sciences", "science", "pharma", "pharmaceuticals",
         "pharmaceutical", "chemicals", "chemical", "chem", "chemie", "agro", "industries", "industry", "enterprises",
         "enterprise", "traders", "trading", "solutions", "technologies", "technology", "tech", "systems",
         "services", "supplies", "supply", "scientific", "healthcare", "health", "hospital", "hospitals",
         "foods", "food", "nutrition", "biotech", "bio", "bioprocess", "products", "manufacturing", "engineering",
         "exports", "imports", "international", "global", "and", "of", "india"}
DISTINCT_MIN = 0.75


def _distinct(key: str, common: set[str]) -> str:
    return "".join(t for t in key.split() if t not in TRADE and t not in common)


def common_words(entities: list[Entity], at_least: int = 3) -> set[str]:
    """Words carried by several names in this list ("Laboratories", "Agro Chem"): shared, they say nothing."""
    seen: dict[str, int] = {}
    for e in entities:
        for t in set(e.key.split()):
            seen[t] = seen.get(t, 0) + 1
    return {t for t, n in seen.items() if n >= at_least}


def alike_beyond_common(ea: Entity, eb: Entity, common: set[str]) -> bool:
    """The words that tell the two businesses apart are spelled alike (or one is the other's initials). False
    for "Alvicorin Laboratories" / "Alvifenn Laboratories": only the trade word is shared."""
    a, b = _distinct(ea.key, common), _distinct(eb.key, common)
    if not a or not b:
        return True                      # nothing distinctive left on one side: let the other rules decide
    return a == b or a.startswith(b) or b.startswith(a) or _ratio(a, b) >= DISTINCT_MIN


def candidate_pairs(entities: list[Entity], threshold: float = 0.0) -> list[Pair]:
    """Scored pairs within blocks; excluded pairs are returned too (band 'excluded') so the agent can
    record why a near-identical pair was not offered."""
    blocks: dict[str, list[Entity]] = {}
    common = common_words(entities)
    for e in entities:
        if not e.key:
            continue
        toks = e.key.split()
        # first word, its first three letters, its letters sorted (transposed letters), the longest word
        # and the space-free name with and without its first word (a prefix such as "Sri" or "New" added to one
        # name), and the sorted word set (word order)
        keys = {"t:" + toks[0], "p:" + toks[0][:3], "a:" + "".join(sorted(toks[0])), "s:" + " ".join(sorted(toks)),
                "l:" + max(toks, key=lambda t: (len(t), t)), "c:" + compact(e.key)}
        if len(toks) >= 2:
            keys.add("c:" + "".join(toks[1:]))          # the name without its first word: "Sri X" vs "X"
        if len(toks) == 1 and 2 <= len(toks[0]) <= 6:
            keys.add("i:" + toks[0])
        elif len(toks) >= 2:
            keys.add("i:" + initials(e.key))
        if e.ident:
            keys.add("id:" + e.ident.strip().lower())
        for k in keys:
            blocks.setdefault(k, []).append(e)
    seen: set[tuple[str, str]] = set()
    out: list[Pair] = []
    for bk, members in blocks.items():
        for ea, eb in combinations(members, 2):
            k = tuple(sorted((ea.key, eb.key)))
            if k in seen or ea.key == eb.key:
                continue
            if bk.startswith("i:") and " " in ea.key and " " in eb.key:
                continue                         # the initials block pairs a short name with a long one only
            seen.add(k)
            p = score_pair(ea, eb, threshold)
            same_id = bool(ea.ident and eb.ident and ea.ident.strip().lower() == eb.ident.strip().lower())
            if (p.band in ("suggest", "review") and not same_id
                    and "one name is the initials of the other" not in p.reasons
                    and not alike_beyond_common(ea, eb, common)):
                p.band = "ignore"
                p.reasons.append("alike only in words several customers share")
            if p.band != "ignore" or p.sim >= REVIEW or p.reasons:
                out.append(p)
    out.sort(key=lambda p: (-p.score, p.a, p.b))
    return out


class UnionFind:
    def __init__(self):
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


# Characters COUNTIF / SUMIF read as wildcards or operators. The Attrition sheet uses the merged name as a
# criterion, so "A*B" would also match "AxxB" and move revenue between customers. Replaced by look-alikes.
_CRITERIA_SAFE = {"*": "∗", "?": "？", "~": "∼"}


def excel_safe_name(name: str) -> tuple[str, bool]:
    """Text that Excel stores as a name, never as a formula, and that COUNTIF/SUMIF match only exactly.
    Returns (text, changed)."""
    s = re.sub(r"\s+", " ", str(name or "")).strip()
    orig = s
    s = s.lstrip("'")
    s = "".join(_CRITERIA_SAFE.get(ch, ch) for ch in s)
    if s[:1] in ("=", "+", "-", "@", "<", ">") or re.fullmatch(r"[\d.,\s/]+", s or "x"):
        # a formula start, a criteria operator, or a name Excel's COUNTIF would read as a number ("0123" = 123)
        s = "’" + s                              # a leading typographic apostrophe: text, not operator
    if len(s) > 250:                                   # COUNTIF criteria over 255 characters fail
        s = s[:250]
    return s, s != orig
