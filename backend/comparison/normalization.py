"""Read a limited grammar of explicit values from original technical claims."""

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Literal

from backend.extraction.grounding import NUMBER, UNIT, convert, normalize


ValueKind = Literal["numeric", "identifier"]
_STRICT_BOUND = re.compile(rf"(?P<op>[<>])\s*(?P<value>{NUMBER})\s*(?P<unit>{UNIT})?")
_TOLERANCE = re.compile(
    rf"(?P<center>{NUMBER})\s*(?P<center_unit>{UNIT})?\s*(?:±|\+/-)\s*"
    rf"(?P<margin>{NUMBER})\s*(?P<margin_unit>{UNIT})?"
)
_IDENTIFIER = re.compile(
    r"(?:(?:ГОСТ(?: Р)?|GOST|ISO|IEC|DIN) )?"
    r"[A-Za-zА-Яа-яЁё0-9]+(?:[/_.×–-][A-Za-zА-Яа-яЁё0-9]+)*"
)


@dataclass(frozen=True)
class Interval:
    low: Decimal | None
    high: Decimal | None
    unit: str | None
    low_closed: bool = True
    high_closed: bool = True


@dataclass(frozen=True)
class Value:
    rule: str
    interval: Interval | None = None
    identifier: str | None = None


def _numeric(raw: str) -> Value | None:
    if raw.casefold().startswith("до"):
        # A standalone "до" does not specify whether equality is permitted.
        return None
    bound = _STRICT_BOUND.fullmatch(raw)
    if bound:
        number, unit = convert(bound["value"], bound["unit"])
        if bound["op"] == ">":
            return Value("exclusive_minimum", Interval(number, None, unit, low_closed=False))
        return Value("exclusive_maximum", Interval(None, number, unit, high_closed=False))
    tolerance = _TOLERANCE.fullmatch(raw)
    if tolerance:
        center_unit, margin_unit = tolerance["center_unit"], tolerance["margin_unit"]
        center, unit = convert(tolerance["center"], center_unit or margin_unit)
        margin, other = convert(tolerance["margin"], margin_unit or center_unit)
        if unit == other and unit != "%" and margin >= 0:
            return Value("absolute_tolerance", Interval(center - margin, center + margin, unit))
        return None
    parsed = normalize(raw)
    if parsed is None:
        return None
    value, unit, limit = parsed
    if limit == "range":
        return Value(limit, Interval(Decimal(value["minimum"]), Decimal(value["maximum"]), unit))
    if value["kind"] == "number":
        point = Decimal(value["value"])
        return Value(limit, Interval(None if limit == "maximum" else point,
                                     None if limit == "minimum" else point, unit))
    return None


def normalize_value(raw: str, kind: ValueKind) -> Value | None:
    raw = unicodedata.normalize("NFC", raw.strip())
    if kind == "identifier":
        if _IDENTIFIER.fullmatch(raw) and any(ch in "0123456789" for ch in raw):
            return Value("exact_identifier", identifier=raw)
        return None
    try:
        # B1 admits 14 integer and 12 fractional digits. SI prefixes add up to six digits.
        with localcontext(prec=50):
            return _numeric(raw)
    except KeyError:
        return None
