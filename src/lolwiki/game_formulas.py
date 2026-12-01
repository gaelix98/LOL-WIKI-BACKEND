"""Spell values from game data (CommunityDragon `*.bin.json`), rendered like the client tooltips.

A spell's ``DataValues`` hold per-rank numbers and its ``mSpellCalculations`` combine them into
the values that Data Dragon tooltips name as ``{{ placeholder }}`` (same names, case-insensitive;
unnamed entries are stored as FNV-1a hashes ``{xxxxxxxx}`` of the lowercase name).

Rendering is symbolic, never estimated: a value is shown per rank, with its scalings
("(+ 20% bonus AD)") and level ranges ("10 – 50 (based on level)"). A calculation part this module
does not understand makes the whole placeholder unresolved, so it stays visible as missing.

Stat codes of ``StatBy*CalculationPart`` (``mStat``) are labeled only where the meaning is confirmed.
Community tables (TERAB1T/LoL-Resolver ``constants.py``) list an older enum; in current client data
codes from 3 upwards are shifted by one (e.g. 4 = attack speed, 12 = maximum health), as the names of
the data values that use them show (``ASCoeff``, ``MRRatio``, ``MaxHealthRatio``, ``EHealthCostPercent``…).
Codes whose meaning the data does not confirm stay unknown, so their placeholders remain unresolved.
``mStatFormula``: 1 base, 2 bonus, otherwise total.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

STAT_NAMES = {0: "AP", 1: "armor", 2: "AD", 4: "attack speed", 6: "magic resistance", 7: "move speed",
              12: "maximum health", 13: "current health", 18: "omnivamp"}
MAX_LEVEL = 18
_EXPRESSION = re.compile(r"^\s*([\w.:{}]+)\s*(?:([*/])\s*(-?\d+(?:\.\d+)?))?\s*$")
# Placeholders that only append optional text in the client (no value).
EMPTY_PLACEHOLDERS = {"spellmodifierdescriptionappend"}


class Unsupported(ValueError):
    """A calculation part that cannot be rendered faithfully."""


def fnv1a(text: str) -> str:
    value = 0x811C9DC5
    for byte in text.lower().encode():
        value = ((value ^ byte) * 0x01000193) & 0xFFFFFFFF
    return f"{{{value:08x}}}"


def stat_label(stat: int, formula: int) -> str:
    if stat not in STAT_NAMES:
        raise Unsupported(f"stat {stat}")
    name = STAT_NAMES[stat]
    if formula == 2:
        return "bonus health" if stat == 12 else f"bonus {name}"
    if formula == 1:
        return "base health" if stat == 12 else f"base {name}"
    return name


@dataclass
class Expr:
    """Per-rank base values plus per-rank coefficients of scalings (index 0 is rank 0)."""
    base: tuple[float, ...]
    terms: dict[tuple, tuple[float, ...]] = field(default_factory=dict)

    @staticmethod
    def const(value: float, ranks: int) -> Expr:
        return Expr((float(value),) * ranks)

    def __add__(self, other: Expr) -> Expr:
        terms = dict(self.terms)
        for key, values in other.terms.items():
            terms[key] = tuple(a + b for a, b in zip(terms.get(key, (0.0,) * len(values)), values))
        return Expr(tuple(a + b for a, b in zip(self.base, other.base)), terms)

    def __mul__(self, other: Expr) -> Expr:
        if self.terms and other.terms:
            raise Unsupported("product of two scaling expressions")
        scalar, expr = (self, other) if not self.terms else (other, self)
        return Expr(tuple(a * b for a, b in zip(expr.base, scalar.base)),
                    {k: tuple(a * b for a, b in zip(v, scalar.base)) for k, v in expr.terms.items()})


def _lookup(mapping: dict, name: str):
    if name in mapping:
        return mapping[name]
    lowered = {k.lower(): v for k, v in mapping.items()}
    if name.lower() in lowered:
        return lowered[name.lower()]
    if not name.startswith("{"):
        return lowered.get(fnv1a(name))
    return None


class Spell:
    """Game data of one spell: ``data_values`` {name: [rank0..]}, ``calculations`` {name: bin object}.

    ``siblings`` maps lowercase script names of the same champion's spells, for tooltip references
    such as ``spell.gnarq:minitotaldamage``.
    """

    def __init__(self, data_values: dict, calculations: dict, effects: list | None = None, ranks: int = 7,
                 siblings: dict | None = None):
        self.data_values = data_values
        self.calculations = calculations
        self.effects = effects or []
        self.siblings = siblings or {}
        self.ranks = max([ranks, *(len(v) for v in data_values.values() if isinstance(v, list))])

    def values(self, name: str) -> tuple[float, ...]:
        found = _lookup(self.data_values, name)
        if found is None:
            raise Unsupported(f"data value {name}")
        values = [float(v) for v in found] + [float(found[-1])] * (self.ranks - len(found))
        return tuple(values[: self.ranks])

    # --- parts ------------------------------------------------------------------------------
    def part(self, part: dict, depth: int = 0) -> Expr:
        if depth > 12 or not isinstance(part, dict):
            raise Unsupported("depth")
        kind = part.get("__type", "")
        r = self.ranks
        coefficient = lambda: float(part.get("mCoefficient", 0.0))  # noqa: E731
        if "mSpellCalculationKey" in part:
            return self.calculation(part["mSpellCalculationKey"], depth + 1)[0]
        if "StartDataValue" in part and "EndDataValue" in part:
            return self._range(self.values(part["StartDataValue"]), self.values(part["EndDataValue"]))
        if kind == "NamedDataValueCalculationPart":
            return Expr(self.values(part["mDataValue"]))
        if kind == "NumberCalculationPart":
            return Expr.const(part.get("mNumber", 0.0), r)
        if kind == "EffectValueCalculationPart":
            index = int(part.get("mEffectIndex", 0))
            if not 0 <= index < len(self.effects):
                raise Unsupported("effect index")
            values = [float(v) for v in self.effects[index]]
            return Expr(tuple((values + [values[-1]] * r)[:r]))
        if kind in ("StatByCoefficientCalculationPart", "StatByNamedDataValueCalculationPart",
                    "StatBySubPartCalculationPart"):
            key = ("stat", stat_label(int(part.get("mStat", 0)), int(part.get("mStatFormula", 0))))
            if kind == "StatByCoefficientCalculationPart":
                values = (coefficient(),) * r
            elif kind == "StatByNamedDataValueCalculationPart":
                values = self.values(part["mDataValue"])
            else:
                sub = self.part(part.get("mSubpart"), depth + 1)
                if sub.terms:
                    raise Unsupported("scaling sub-part")
                values = sub.base
            return Expr((0.0,) * r, {key: values})
        if kind == "AbilityResourceByCoefficientCalculationPart":
            formula = int(part.get("mStatFormula", 0))
            key = ("resource", "bonus" if formula == 2 else "base" if formula == 1 else "maximum")
            return Expr((0.0,) * r, {key: (coefficient(),) * r})
        if kind in ("BuffCounterByCoefficientCalculationPart", "BuffCounterByNamedDataValueCalculationPart"):
            values = (coefficient(),) * r if "mCoefficient" in part else self.values(part["mDataValue"])
            return Expr((0.0,) * r, {("stacks", "per stack"): values})
        if kind == "ByCharLevelInterpolationCalculationPart":
            return self._range((float(part.get("mStartValue", 0.0)),) * r, (float(part.get("mEndValue", 0.0)),) * r)
        if kind == "ByCharLevelBreakpointsCalculationPart":
            start, end = breakpoints(part)
            return self._range((start,) * r, (end,) * r)
        if kind == "ByCharLevelFormulaCalculationPart":
            values = part.get("mValues") or []
            if len(values) <= MAX_LEVEL:
                raise Unsupported("level formula")
            return self._range((float(values[1]),) * r, (float(values[MAX_LEVEL]),) * r)
        if kind == "SumOfSubPartsCalculationPart":
            return self._sum(part.get("mSubparts") or [], depth)
        if kind == "ProductOfSubPartsCalculationPart":
            return self.part(part.get("mPart1"), depth + 1) * self.part(part.get("mPart2"), depth + 1)
        raise Unsupported(kind or "part")

    def _range(self, start: tuple[float, ...], end: tuple[float, ...]) -> Expr:
        if start == end:
            return Expr(start)
        return Expr((0.0,) * self.ranks, {("level", "start"): start, ("level", "end"): end})

    def _sum(self, parts: list, depth: int) -> Expr:
        total = Expr.const(0.0, self.ranks)
        for item in parts:
            total = total + self.part(item, depth + 1)
        return total

    # --- calculations -----------------------------------------------------------------------
    def calculation(self, name: str, depth: int = 0) -> tuple[Expr, bool, int | None]:
        """(expression, displayed as percent, precision) of a named calculation."""
        calc = _lookup(self.calculations, name)
        if calc is None or depth > 12:
            raise Unsupported(f"calculation {name}")
        kind = calc.get("__type", "")
        percent = bool(calc.get("mDisplayAsPercent"))
        precision = calc.get("mPrecision")
        if kind == "GameCalculationModified":
            expr, inner_percent, inner_precision = self.calculation(calc["mModifiedGameCalculation"], depth + 1)
            expr = expr * self.part(calc["mMultiplier"], depth + 1) if "mMultiplier" in calc else expr
            return expr, percent or inner_percent, precision if precision is not None else inner_precision
        if kind == "GameCalculationConditional":
            default = calc.get("mDefaultGameCalculation")
            if not isinstance(default, str):
                raise Unsupported("conditional")
            return self.calculation(default, depth + 1)
        if kind != "GameCalculation":
            raise Unsupported(kind or "calculation")
        expr = self._sum(calc.get("mFormulaParts") or [], depth)
        if "mMultiplier" in calc:
            expr = expr * self.part(calc["mMultiplier"], depth + 1)
        return expr, percent, precision

    def resolve(self, placeholder: str, max_rank: int, resource: str = "") -> str:
        """Rendered value of a tooltip placeholder; raises Unsupported when unknown."""
        if placeholder.strip().lower() in EMPTY_PLACEHOLDERS:
            return ""
        reference = re.match(r"^\s*spell\.([\w]+):(.+)$", placeholder, re.I)
        if reference:
            sibling = self.siblings.get(reference[1].lower())
            if sibling is None:
                raise Unsupported(f"spell {reference[1]}")
            return sibling.resolve(reference[2], max_rank, resource)
        match = _EXPRESSION.match(placeholder)
        if not match:
            raise Unsupported(placeholder)
        name, operator, operand = match.groups()
        percent, precision = False, None
        if _lookup(self.calculations, name) is not None:
            expr, percent, precision = self.calculation(name)
        else:
            expr = Expr(self.values(name))
        if operator:
            factor = float(operand) if operator == "*" else 1 / float(operand)
            expr = expr * Expr.const(factor, self.ranks)
        return render(expr, max_rank, percent, precision, resource)


def breakpoints(part: dict) -> tuple[float, float]:
    """Values at level 1 and 18 of a ``ByCharLevelBreakpointsCalculationPart``.

    Each breakpoint replaces the per-level bonus from its level on (0 unless it sets
    ``mBonusPerLevelAtAndAfter``) and may add a one-off ``mAdditionalBonusAtThisLevel``.
    """
    value = float(part.get("mLevel1Value", 0.0))
    per_level = float(part.get("mInitialBonusPerLevel", 0.0))
    points = {int(p.get("mLevel", 0)): p for p in part.get("mBreakpoints") or []}
    start = value
    for level in range(2, MAX_LEVEL + 1):
        if point := points.get(level):
            per_level = float(point.get("mBonusPerLevelAtAndAfter", 0.0))
            value += float(point.get("mAdditionalBonusAtThisLevel", 0.0))
        value += per_level
    return start, value


# --- rendering ----------------------------------------------------------------------------------

def number(value: float, precision: int | None = None) -> str:
    if not math.isfinite(value):
        raise Unsupported("number")
    digits = 3 if precision is None else max(0, int(precision))
    text = f"{round(value, digits):.{digits}f}".rstrip("0").rstrip(".") if digits else f"{round(value):.0f}"
    return "0" if text in ("-0", "") else text


def ranked(values: tuple[float, ...], max_rank: int, scale: float = 1.0, precision: int | None = None) -> str:
    shown = values[1: max_rank + 1] if len(values) > max_rank else values[-1:]
    texts = [number(v * scale, precision) for v in shown]
    return texts[0] if len(set(texts)) == 1 else " / ".join(texts)


def render(expr: Expr, max_rank: int, percent: bool = False, precision: int | None = None,
           resource: str = "") -> str:
    scale = 100.0 if percent else 1.0
    unit = "%" if percent else ""
    start, end = expr.terms.get(("level", "start")), expr.terms.get(("level", "end"))
    if start and end:
        low = tuple(b + s for b, s in zip(expr.base, start))
        high = tuple(b + e for b, e in zip(expr.base, end))
        head = f"{ranked(low, max_rank, scale, precision)}{unit} – {ranked(high, max_rank, scale, precision)}{unit} (based on level)"
    elif any(v for v in expr.base[1: max_rank + 1] or expr.base):
        head = f"{ranked(expr.base, max_rank, scale, precision)}{unit}"
    else:
        head = ""
    scalings = []
    for (kind, label), values in expr.terms.items():
        if kind == "level" or not any(values):
            continue
        if kind == "resource":
            label = f"{label} {resource.lower() or 'resource'}"
        if kind == "stacks":
            scalings.append(f"{ranked(values, max_rank, scale)}{unit} per stack")
        elif percent:
            scalings.append(f"{ranked(values, max_rank, 100 * 100)}% per 100 {label}")
        else:
            scalings.append(f"{ranked(values, max_rank, 100)}% {label}")
    if not head and not scalings:
        return f"0{unit}"
    if not head:
        return " ".join([scalings[0], *(f"(+ {s})" for s in scalings[1:])])
    return " ".join([head, *(f"(+ {s})" for s in scalings)])


PLACEHOLDER = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


def resolve_tooltip(text: str, spell: Spell, max_rank: int, resource: str = "") -> tuple[str, dict, list]:
    """(text with resolvable placeholders replaced, {placeholder: value}, [unresolved placeholders])."""
    values: dict[str, str] = {}
    missing: list[str] = []

    def substitute(match: re.Match) -> str:
        name = match[1]
        try:
            value = spell.resolve(name, max_rank, resource)
        except (Unsupported, KeyError, TypeError, ValueError, ZeroDivisionError):
            if name not in missing:
                missing.append(name)
            return match[0]
        if value:
            values.setdefault(name, value)
        return value

    return PLACEHOLDER.sub(substitute, text), values, missing
