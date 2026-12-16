"""Cached results for the formulas in a written workbook.

openpyxl saves formulas without their results. Desktop Excel (editing enabled) recalculates on open, but
Protected View, Quick Look, browser and IDE previews show the stored result only, which is empty, so every
FSA cell reads 0. This module evaluates the workbook's formulas in deterministic Python and stores each
result next to its formula. The formulas stay in place and remain the authority: Excel still does a full
recalculation on load (fullCalcOnLoad), so the stored results only matter where nothing recalculates.

Scope: the formula shapes GT's FSA template and our links use: cell / range / cross-sheet references,
+ - * / ^ & and comparisons, SUM, SUMIF, SUMIFS, AVERAGE, MEDIAN, MAX, MIN, IFERROR, ABS, ROUND, and (for the
Attrition sheet) IF, AND, OR, COUNTIF, ROUNDUP, ROUNDDOWN, INDEX, MATCH (exact), SUMPRODUCT and LARGE. A formula
outside that scope, or inside a circular chain (CR's tax amortisation block), is left without a cached value
(Excel computes it as before); nothing is guessed.
"""
from __future__ import annotations

import os
import re
import shutil
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, time
import tempfile
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

from openpyxl.utils import column_index_from_string, get_column_letter


@dataclass
class Results:
    values: dict[tuple[str, int, int], object] = field(default_factory=dict)
    unsettled: list = field(default_factory=list)
    skipped: int = 0


class XlError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class Unsupported(Exception):
    pass


_TOKEN = re.compile(r"""
    (?P<ws>\s+)
  | (?P<str>"(?:[^"]|"")*")
  | (?P<err>\#(?:REF!|DIV/0!|VALUE!|NAME\?|N/A|NUM!|NULL!))
  | (?P<ref>(?:(?:'(?:[^']|'')+'|[A-Za-z_][\w\.]*)!)?\$?[A-Z]{1,3}\$?\d+(?::\$?[A-Z]{1,3}\$?\d+)?)
  | (?P<func>[A-Z][A-Z0-9\.]*\()
  | (?P<num>\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+)
  | (?P<op><>|<=|>=|[-+*/^&=<>(),%])
""", re.X)

_CELL = re.compile(r"\$?([A-Z]{1,3})\$?(\d+)")


def _tokens(formula: str) -> list[tuple[str, str]]:
    out, pos = [], 0
    while pos < len(formula):
        m = _TOKEN.match(formula, pos)
        if not m:
            raise Unsupported(formula[pos:pos + 20])
        if m.lastgroup != "ws":
            out.append((m.lastgroup, m.group()))
        pos = m.end()
    return out


class Range:
    def __init__(self, sheet: str, r1: int, c1: int, r2: int, c2: int):
        self.sheet, self.r1, self.c1, self.r2, self.c2 = sheet, min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)

    def shape(self):
        return self.r2 - self.r1 + 1, self.c2 - self.c1 + 1


class Calc:
    def __init__(self, wb):
        self.wb = wb
        self.cache: dict[tuple[str, int, int], object] = {}
        self.stack: set[tuple[str, int, int]] = set()
        self.cycle_members: set[tuple[str, int, int]] = set()
        self.formula_tokens: dict[tuple[str, str], list[tuple[str, str]]] = {}

    def _tokens_for(self, sheet: str, text: str):
        key = (sheet, text)
        if key not in self.formula_tokens:
            self.formula_tokens[key] = _tokens(text[1:] if text.startswith("=") else text)
        return self.formula_tokens[key]

    # ---- cell access -------------------------------------------------------------------------------
    def value(self, sheet: str, row: int, col: int):
        key = (sheet, row, col)
        if key in self.cache:
            v = self.cache[key]
            if isinstance(v, (XlError, Unsupported)):
                raise v
            return v
        if key in self.stack:
            self.cycle_members.update(self.stack)
            self.cycle_members.add(key)
            raise Unsupported("circular reference")
        if sheet not in self.wb.sheetnames:
            raise XlError("#REF!")
        cell = self.wb[sheet]._cells.get((row, col))
        v = cell.value if cell is not None else None
        if isinstance(v, str) and v.startswith("="):
            self.stack.add(key)
            try:
                v = self.formula(sheet, v)
            except (XlError, Unsupported) as e:
                self.cache[key] = e
                raise
            finally:
                self.stack.discard(key)
        elif isinstance(v, (date, datetime, time)):
            from openpyxl.utils.datetime import to_excel
            v = to_excel(v)
        self.cache[key] = v
        return v

    def values(self, rng: Range) -> list:
        return [self.value(rng.sheet, r, c) for r in range(rng.r1, rng.r2 + 1) for c in range(rng.c1, rng.c2 + 1)]

    # ---- parsing -----------------------------------------------------------------------------------
    def formula(self, sheet: str, text: str):
        saved = getattr(self, "toks", None), getattr(self, "i", 0), getattr(self, "sheet", None)
        self.toks, self.i, self.sheet = self._tokens_for(sheet, text), 0, sheet   # a referenced formula parses nested
        try:
            v = self._cmp()
            if self.i != len(self.toks):
                raise Unsupported(text)
            return self._scalar(v)
        finally:
            self.toks, self.i, self.sheet = saved

    def _peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def _take(self):
        t = self._peek()
        self.i += 1
        return t

    def _cmp(self):
        a = self._concat()
        while self._peek()[1] in ("=", "<>", "<", ">", "<=", ">="):
            op = self._take()[1]
            b = self._concat()
            a = _compare(self._scalar(a), self._scalar(b), op)
        return a

    def _concat(self):
        a = self._add()
        while self._peek()[1] == "&":
            self._take()
            b = self._add()
            a = _text(self._scalar(a)) + _text(self._scalar(b))
        return a

    def _add(self):
        a = self._mul()
        while self._peek()[1] in ("+", "-"):
            op = self._take()[1]
            b = self._mul()
            x, y = _num(self._scalar(a)), _num(self._scalar(b))
            a = x + y if op == "+" else x - y
        return a

    def _mul(self):
        a = self._pow()
        while self._peek()[1] in ("*", "/"):
            op = self._take()[1]
            b = self._pow()
            x, y = _num(self._scalar(a)), _num(self._scalar(b))
            if op == "*":
                a = x * y
            elif y == 0:
                raise XlError("#DIV/0!")
            else:
                a = x / y
        return a

    def _pow(self):
        a = self._unary()
        while self._peek()[1] == "^":
            self._take()
            b = self._unary()
            a = _num(self._scalar(a)) ** _num(self._scalar(b))
        return a

    def _unary(self):
        if self._peek()[1] in ("-", "+"):
            op = self._take()[1]
            v = _num(self._scalar(self._unary()))
            return -v if op == "-" else v
        v = self._atom()
        if self._peek()[1] == "%":
            self._take()
            v = _num(self._scalar(v)) / 100
        return v

    def _atom(self):
        kind, text = self._take()
        if kind == "num":
            return float(text)
        if kind == "str":
            return text[1:-1].replace('""', '"')
        if kind == "err":
            raise XlError(text)
        if kind == "ref":
            return self._ref(text)
        if kind == "func":
            return self._call(text[:-1].upper())
        if text == "(":
            v = self._cmp()
            if self._take()[1] != ")":
                raise Unsupported("bracket")
            return v
        raise Unsupported(str(text))

    def _ref(self, text: str):
        sheet = self.sheet
        if "!" in text:
            s, text = text.rsplit("!", 1)
            sheet = s[1:-1].replace("''", "'") if s.startswith("'") else s
        parts = text.split(":")
        (c1, r1), (c2, r2) = (_CELL.match(parts[0]).groups(), _CELL.match(parts[-1]).groups())
        return Range(sheet, int(r1), column_index_from_string(c1), int(r2), column_index_from_string(c2))

    def _args(self) -> list:
        args = []
        if self._peek()[1] == ")":
            self._take()
            return args
        while True:
            args.append(self._cmp())
            t = self._take()[1]
            if t == ")":
                return args
            if t != ",":
                raise Unsupported("argument list")

    def _call(self, name: str):
        if name == "IFERROR":
            start = self.i
            try:
                v = self._scalar(self._cmp())
                if self._take()[1] != ",":
                    raise Unsupported("IFERROR")
                self._skip_arg()
                if self._take()[1] != ")":              # the closing bracket (was left unread before)
                    raise Unsupported("IFERROR")
                return v
            except XlError:
                self.i = start
                self._skip_arg()
                self._take()                            # ","
                v = self._scalar(self._cmp())
                self._take()                            # ")"
                return v
        if name == "IF":                                # lazy, as Excel: the branch not taken is never evaluated
            cond = self._scalar(self._cmp())
            if isinstance(cond, str):
                raise XlError("#VALUE!")
            truthy = bool(_num(cond)) if cond is not None else False
            if self._take()[1] != ",":
                raise Unsupported("IF")
            if truthy:
                v = self._scalar(self._cmp())
                if self._peek()[1] == ",":
                    self._take()
                    self._skip_arg()
            else:
                self._skip_arg()
                if self._peek()[1] == ",":
                    self._take()
                    v = self._scalar(self._cmp())
                else:
                    v = False
            if self._take()[1] != ")":
                raise Unsupported("IF")
            return v
        args = self._args()
        if name in ("AND", "OR"):
            flags = []
            for a in args:
                vals = self.values(a) if isinstance(a, Range) else [self._scalar(a)]
                for v in vals:
                    if isinstance(v, str) and isinstance(a, Range):
                        continue                         # text in a range is ignored
                    if isinstance(v, str):
                        raise XlError("#VALUE!")
                    if v is None and isinstance(a, Range):
                        continue
                    flags.append(bool(_num(v)))
            if not flags:
                raise XlError("#VALUE!")
            return all(flags) if name == "AND" else any(flags)
        if name == "COUNTIF":
            rng, test = args[0], _criterion(self._scalar(args[1]))
            if not isinstance(rng, Range):
                raise Unsupported("COUNTIF needs a range")
            return float(sum(1 for v in self.values(rng) if test(v)))
        if name in ("ROUNDUP", "ROUNDDOWN"):
            x, d = _num(self._scalar(args[0])), int(_num(self._scalar(args[1]))) if len(args) > 1 else 0
            return _round_dir(x, d, up=name == "ROUNDUP")
        if name == "INDEX":
            rng = args[0]
            if not isinstance(rng, Range):
                raise Unsupported("INDEX needs a range")
            h, w = rng.shape()
            i = int(_num(self._scalar(args[1]))) if len(args) > 1 else 0
            j = int(_num(self._scalar(args[2]))) if len(args) > 2 else 0
            if len(args) == 2 and h == 1:               # a single row: the one index is the column
                i, j = 1, i
            elif len(args) == 2 and w == 1:
                j = 1
            if not (1 <= i <= h and 1 <= j <= w):
                raise XlError("#REF!")
            return self.value(rng.sheet, rng.r1 + i - 1, rng.c1 + j - 1)
        if name == "MATCH":
            want, rng = self._scalar(args[0]), args[1]
            kind = int(_num(self._scalar(args[2]))) if len(args) > 2 else 1
            if kind != 0 or not isinstance(rng, Range):
                raise Unsupported("MATCH (exact match on a range only)")
            for n, v in enumerate(self.values(rng), 1):
                if v is None or want is None:
                    continue
                if isinstance(v, str) and isinstance(want, str):
                    if v.lower() == want.lower():
                        return float(n)
                elif not isinstance(v, str) and not isinstance(want, str) and _num(v) == _num(want):
                    return float(n)
            raise XlError("#N/A")
        if name == "SUMPRODUCT":
            if not args or any(not isinstance(a, Range) for a in args):
                raise Unsupported("SUMPRODUCT needs ranges")
            if any(a.shape() != args[0].shape() for a in args):
                raise XlError("#VALUE!")
            cols = [self.values(a) for a in args]
            total = 0.0
            for vals in zip(*cols):
                p = 1.0
                for v in vals:
                    p *= float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
                total += p
            return total
        if name == "LARGE":
            nums = sorted(self._numbers(args[:1]), reverse=True)
            k = int(_num(self._scalar(args[1])))
            if not 1 <= k <= len(nums):
                raise XlError("#NUM!")
            return nums[k - 1]
        if name in ("SUM", "AVERAGE", "MEDIAN", "MAX", "MIN"):
            nums = self._numbers(args)
            if name == "SUM":
                return sum(nums)
            if name == "MAX":
                return max(nums) if nums else 0.0
            if name == "MIN":
                return min(nums) if nums else 0.0
            if not nums:
                raise XlError("#DIV/0!" if name == "AVERAGE" else "#NUM!")
            return sum(nums) / len(nums) if name == "AVERAGE" else statistics.median(nums)
        if name == "SUMIF":
            crit_rng, crit = args[0], self._scalar(args[1])
            sum_rng = args[2] if len(args) > 2 else args[0]
            return self._sumifs(sum_rng, [(crit_rng, crit)])
        if name == "SUMIFS":
            pairs = [(args[i], self._scalar(args[i + 1])) for i in range(1, len(args), 2)]
            return self._sumifs(args[0], pairs)
        if name == "ABS":
            return abs(_num(self._scalar(args[0])))
        if name == "ROUND":
            return round(_num(self._scalar(args[0])), int(_num(self._scalar(args[1]))))
        raise Unsupported(name)

    def _skip_arg(self):
        depth = 0
        while self.i < len(self.toks):
            t = self._peek()[1]
            if depth == 0 and t in (",", ")"):
                return
            if t == "(" or self._peek()[0] == "func":
                depth += 1
            elif t == ")":
                depth -= 1
            self.i += 1

    def _numbers(self, args) -> list[float]:
        out = []
        for a in args:
            if isinstance(a, Range):                    # ranges: numbers only, text and blanks ignored
                out += [float(v) for v in self.values(a) if isinstance(v, (int, float)) and not isinstance(v, bool)]
            else:
                out.append(_num(a))
        return out

    def _sumifs(self, sum_rng: Range, pairs) -> float:
        if not isinstance(sum_rng, Range) or any(not isinstance(r, Range) for r, _ in pairs):
            raise Unsupported("SUMIFS needs ranges")
        h, w = sum_rng.shape()
        tests = [(r, _criterion(c)) for r, c in pairs]
        if any(r.shape() != (h, w) for r, _ in tests):
            raise XlError("#VALUE!")
        total = 0.0
        for dr in range(h):
            for dc in range(w):
                if all(t(self.value(r.sheet, r.r1 + dr, r.c1 + dc)) for r, t in tests):
                    v = self.value(sum_rng.sheet, sum_rng.r1 + dr, sum_rng.c1 + dc)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        total += v
        return total

    def _scalar(self, v):
        if isinstance(v, Range):
            if v.shape() != (1, 1):
                raise Unsupported("range used as a value")
            return self.value(v.sheet, v.r1, v.c1)
        return v


def _num(v) -> float:
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.replace(",", ""))
        except ValueError:
            raise XlError("#VALUE!") from None
    raise XlError("#VALUE!")


def _round_dir(x: float, digits: int, up: bool) -> float:
    """Excel's ROUNDUP / ROUNDDOWN: away from / towards zero. The scaled value is first rounded to 9
    decimals so binary noise does not push it over a step (ROUNDUP(0.07, 2) is 0.07, not 0.08)."""
    import math
    scale = 10.0 ** digits
    s = round(abs(x) * scale, 9)
    s = math.ceil(s) if up else math.floor(s)
    return math.copysign(s / scale, x) if s else 0.0


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return format(v, ".15g")
    return str(v)


def _compare(a, b, op):
    a = 0.0 if a is None and isinstance(b, (int, float)) else ("" if a is None else a)
    b = 0.0 if b is None and isinstance(a, (int, float)) else ("" if b is None else b)
    if isinstance(a, str) and isinstance(b, str):
        a, b = a.lower(), b.lower()
    elif isinstance(a, str) != isinstance(b, str):
        return op in ("<>",) if op in ("=", "<>") else (op in (">", ">=")) == isinstance(a, str)
    return {"=": a == b, "<>": a != b, "<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]


def _criterion(c):
    """Excel's SUMIF criterion: number, '=x', '<>x', '<n' ..., or text with * ? ~ wildcards, case-insensitive."""
    if c is None:
        c = 0.0                                          # an empty criteria cell matches zero
    if isinstance(c, (int, float)) and not isinstance(c, bool):
        return lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) == float(c)
    s = str(c)
    m = re.match(r"^(<>|<=|>=|=|<|>)(.*)$", s, re.S)
    op, rest = (m.group(1), m.group(2)) if m else ("=", s)
    try:
        n = float(rest)
    except ValueError:
        n = None
    if n is not None and op in ("<", ">", "<=", ">=", "=", "<>"):
        def num_test(v):
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return _compare(float(v), n, op)
            return op == "<>"
        return num_test
    if op in ("<", ">", "<=", ">="):
        return lambda v: isinstance(v, str) and _compare(v, rest, op)
    pat = re.compile("^" + _wildcard(rest) + "$", re.I | re.S) if rest else None

    def text_test(v):
        if rest == "":
            hit = v is None or v == ""
        else:
            hit = isinstance(v, str) and bool(pat.match(v))
        return hit if op == "=" else not hit
    return text_test


def _wildcard(s: str) -> str:
    out, i = [], 0
    while i < len(s):
        ch = s[i]
        if ch == "~" and i + 1 < len(s) and s[i + 1] in "*?~":
            out.append(re.escape(s[i + 1]))
            i += 2
            continue
        out.append(".*" if ch == "*" else "." if ch == "?" else re.escape(ch))
        i += 1
    return "".join(out)


# ---- public calculation interface -------------------------------------------------------------------

def _formula_dependencies(wb, formula_cells, calc=None):
    """Build formula-to-formula edges, including cells named through ranges."""
    formulas = set(formula_cells)
    order = {name: i for i, name in enumerate(wb.sheetnames)}
    deps = {key: set() for key in formula_cells}
    calc = calc or Calc(wb)
    for key in formula_cells:
        sheet, _, _ = key
        cell = wb[sheet]._cells[(key[1], key[2])]
        try:
            tokens = calc._tokens_for(sheet, cell.value)
        except Unsupported:
            continue
        calc.sheet = sheet
        for kind, token in tokens:
            if kind != "ref":
                continue
            try:
                ref = calc._ref(token)
            except (AttributeError, ValueError):
                continue
            # The dependency graph is small enough for GT's model and is needed to find range cycles too.
            if ref.shape()[0] * ref.shape()[1] > 50000:
                continue
            for row in range(ref.r1, ref.r2 + 1):
                for col in range(ref.c1, ref.c2 + 1):
                    target = (ref.sheet, row, col)
                    deps[key].add(target)
    return deps


def _strong_components(graph):
    """Kosaraju SCC without recursion (the template has dependency chains over 4,000 cells)."""
    seen, finish = set(), []
    for root in graph:
        if root in seen: continue
        seen.add(root)
        todo = [(root, iter(graph[root]))]
        while todo:
            node, children = todo[-1]
            nxt = next(children, None)
            if nxt is None:
                finish.append(node); todo.pop()
            elif nxt in graph and nxt not in seen:
                seen.add(nxt); todo.append((nxt, iter(graph[nxt])))
    reverse = {node: set() for node in graph}
    for node, children in graph.items():
        for child in children:
            if child in reverse:
                reverse[child].add(node)
    seen.clear(); out = []
    for root in reversed(finish):
        if root in seen: continue
        part, todo = [], [root]; seen.add(root)
        while todo:
            node = todo.pop(); part.append(node)
            for nxt in reverse[node]:
                if nxt not in seen: seen.add(nxt); todo.append(nxt)
        out.append(part)
    return out


def _recalculate(wb, previous: Results | None = None, affected: set | None = None,
                 dependencies: dict | None = None, calc: Calc | None = None) -> Results:
    calc = calc or Calc(wb)
    values = dict(previous.values) if previous is not None else {}
    if previous is not None:
        for key, value in previous.values.items():
            calc.cache[key] = XlError(value) if isinstance(value, str) and value in {
                "#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#N/A", "#NUM!", "#NULL!"} else value
    unsettled = [item for item in (previous.unsettled if previous else [])
                 if affected is None or not (set(item.get("cells", [])) & affected)]
    order = {name: i for i, name in enumerate(wb.sheetnames)}
    formula_cells = []
    for ws in wb:
        for (row, col), cell in ws._cells.items():
            if isinstance(cell.value, str) and cell.value.startswith("="):
                formula_cells.append((ws.title, row, col))
    formula_cells.sort(key=lambda k: (order[k[0]], k[1], k[2]))
    dependencies = dependencies or _formula_dependencies(wb, formula_cells, calc)
    todo = formula_cells if affected is None else [key for key in formula_cells if key in affected]
    if affected is not None:
        for key in todo:
            values.pop(key, None)
            calc.cache.pop(key, None)
    formula_dependencies = {key: refs & set(dependencies) for key, refs in dependencies.items()}
    cycles = [part for part in _strong_components(formula_dependencies)
              if (len(part) > 1 or (part and part[0] in dependencies[part[0]]))
              and (affected is None or set(part) & affected)]
    cyclic = set()
    max_iter = int(getattr(wb.calculation, "iterateCount", 100) or 100)
    delta = float(getattr(wb.calculation, "iterateDelta", 0.0001) or 0.0001)
    for part in cycles:
        members = sorted(part, key=lambda k: (order[k[0]], k[1], k[2]))
        cyclic.update(members)
        for key in members: calc.cache[key] = 0.0
        settled = False
        has_error = False
        for _ in range(max_iter):
            largest = 0.0
            for key in members:
                sheet, row, col = key
                cell = wb[sheet]._cells[(row, col)]
                before = calc.cache.get(key, 0.0)
                try:
                    after = calc.formula(sheet, cell.value)
                    if isinstance(after, (int, float)) and not isinstance(after, bool):
                        largest = max(largest, abs(float(after) - float(before)))
                    elif after != before:
                        largest = float("inf")
                    calc.cache[key] = after
                except XlError as exc:
                    calc.cache[key] = exc
                    has_error = True
                except Unsupported:
                    calc.cache[key] = Unsupported("cycle formula unsupported")
                    has_error = True
            if has_error or largest < delta:
                settled = True
                break
        if not settled:
            unsettled.append({"cells": members, "reason": "cycle did not settle"})
            for key in members: calc.cache[key] = "#UNSETTLED!"
    for key in todo:
        if key in cyclic and key in calc.cache:
            value = calc.cache[key]
            values[key] = value.code if isinstance(value, XlError) else "#UNSETTLED!" if isinstance(value, Unsupported) else value
            continue
        try:
            values[key] = calc.value(*key)
        except XlError as exc:
            values[key] = exc.code
        except Unsupported:
            calc.cache[key] = Unsupported("unsupported formula")
    skipped = (previous.skipped if previous and affected is not None else 0) + sum(1 for key in todo if key not in values)
    return Results(values=values, unsettled=unsettled, skipped=skipped)


def recalculate(wb) -> Results:
    """Evaluate every formula cell in every sheet. Values are keyed by (sheet, row, column)."""
    return _recalculate(wb)


def recalculate_after(wb, results: Results, changed: set[tuple[str, int, int]]) -> Results:
    """Recalculate formulas that depend on changed inputs, including range references and cycles."""
    formula_cells = [(ws.title, row, col) for ws in wb for (row, col), cell in ws._cells.items()
                     if isinstance(cell.value, str) and cell.value.startswith("=")]
    calc = Calc(wb)
    dependencies = _formula_dependencies(wb, formula_cells, calc)
    reverse = {key: set() for key in dependencies}
    for formula, refs in dependencies.items():
        for ref in refs:
            reverse.setdefault(ref, set()).add(formula)
    affected, stack = set(), list(changed)
    while stack:
        key = stack.pop()
        for dependent in reverse.get(key, ()):
            if dependent not in affected:
                affected.add(dependent)
                stack.append(dependent)
    return _recalculate(wb, results, affected, dependencies, calc)


def cache_values(path: Path, wb, sheets: list[str] | None = None) -> dict:
    """Evaluate formulas and store cached values. Defaults to every sheet in the workbook."""
    calc_results = recalculate(wb)
    results: dict[str, dict[str, object]] = {}
    stats = {"cached": 0, "errors": 0, "skipped": 0}
    allowed = set(sheets) if sheets is not None else set(wb.sheetnames)
    for (sheet, row, col), value in calc_results.values.items():
        if sheet not in allowed:
            continue
        results.setdefault(sheet, {})[f"{get_column_letter(col)}{row}"] = value
        stats["cached"] += 1
        if isinstance(value, str) and value.startswith("#"):
            stats["errors"] += 1
    stats["skipped"] = calc_results.skipped
    _inject(path, results)
    return stats


def _sheet_files(z: zipfile.ZipFile) -> dict[str, str]:
    wbx = z.read("xl/workbook.xml").decode("utf8")
    rels = z.read("xl/_rels/workbook.xml.rels").decode("utf8")
    target = {m.group(1): m.group(2) for m in re.finditer(r'<Relationship[^>]*?Id="([^"]+)"[^>]*?Target="([^"]+)"', rels)}
    target.update({m.group(2): m.group(1) for m in re.finditer(r'<Relationship[^>]*?Target="([^"]+)"[^>]*?Id="([^"]+)"', rels)})
    out = {}
    for m in re.finditer(r"<sheet\b[^>]*>", wbx):
        tag = m.group()
        name = re.search(r'name="([^"]*)"', tag).group(1)
        rid = re.search(r'r:id="([^"]+)"', tag).group(1)
        t = target[rid].lstrip("/")
        out[_unescape(name)] = t if t.startswith("xl/") else "xl/" + t
    return out


def _unescape(s: str) -> str:
    return s.replace("&quot;", '"').replace("&apos;", "'").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


_FCELL = re.compile(r'<c r="([A-Z]+\d+)"([^>]*)>(<f>.*?</f>|<f [^>]*>.*?</f>|<f[^>]*/>)(?:<v>[^<]*</v>|<v\s*/>)?</c>', re.S)


def _inject(path: Path, results: dict[str, dict[str, object]]) -> None:
    with zipfile.ZipFile(path) as z:
        files = _sheet_files(z)
        by_file = {files[s]: v for s, v in results.items() if s in files}
        fd, tmp_name = tempfile.mkstemp(suffix=".xlsx", dir=path.parent)
        os.close(fd)                               # Windows will not move a file whose handle is still open
        tmp = Path(tmp_name)
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as out:
            for item in z.infolist():
                data = z.read(item.filename)
                vals = by_file.get(item.filename)
                if vals:
                    data = _FCELL.sub(lambda m: _cell_xml(m, vals), data.decode("utf8")).encode("utf8")
                out.writestr(item, data)
    shutil.move(str(tmp), path)


def _cell_xml(m: re.Match, vals: dict) -> str:
    ref, attrs, f = m.group(1), m.group(2), m.group(3)
    if ref not in vals:
        return m.group()
    v = vals[ref]
    attrs = re.sub(r'\s+t="[^"]*"', "", attrs)
    if isinstance(v, XlError):
        return f'<c r="{ref}"{attrs} t="e">{f}<v>{escape(v.code)}</v></c>'
    if isinstance(v, bool):
        return f'<c r="{ref}"{attrs} t="b">{f}<v>{int(v)}</v></c>'
    if isinstance(v, (int, float)):
        return f'<c r="{ref}"{attrs}>{f}<v>{repr(float(v))}</v></c>'
    if v is None:
        return f'<c r="{ref}"{attrs}>{f}<v>0</v></c>'       # Excel shows a reference to a blank cell as 0
    return f'<c r="{ref}"{attrs} t="str">{f}<v>{escape(str(v))}</v></c>'
