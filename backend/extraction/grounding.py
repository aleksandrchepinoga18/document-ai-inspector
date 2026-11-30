"""Verify whole claims and independently normalize supported value expressions."""

import re
from decimal import Decimal

from backend.extraction.schemas import Candidate, ExtractedField, Source, SourceRefCandidate


UNITS = {
    "V": ("V", 1), "В": ("V", 1), "kV": ("V", 1000), "кВ": ("V", 1000),
    "mV": ("V", "0.001"), "мВ": ("V", "0.001"),
    "A": ("A", 1), "А": ("A", 1), "mA": ("A", "0.001"), "мА": ("A", "0.001"),
    "W": ("W", 1), "Вт": ("W", 1), "kW": ("W", 1000), "кВт": ("W", 1000),
    "mW": ("W", "0.001"), "мВт": ("W", "0.001"), "MW": ("W", 1000000), "МВт": ("W", 1000000),
    "Hz": ("Hz", 1), "Гц": ("Hz", 1), "kHz": ("Hz", 1000), "кГц": ("Hz", 1000),
    "MHz": ("Hz", 1000000), "МГц": ("Hz", 1000000),
    "%": ("%", 1), "°C": ("°C", 1), "°С": ("°C", 1),
}
NUMBER = r"[+\-−]?[0-9]{1,14}(?:[.,][0-9]{1,12})?"
UNIT = r"(?:[^\W\d_]+|%|°[CС])"
RANGE = re.compile(
    rf"(?P<start>{NUMBER})\s*(?P<u1>{UNIT})?\s*(?:\.\.\.|…|[–—-])\s*"
    rf"(?P<end>{NUMBER})\s*(?P<u2>{UNIT})?"
)
FROM_TO = re.compile(
    rf"(?:от|from)\s+(?P<start>{NUMBER})\s*(?P<u1>{UNIT})?\s+(?:до|to)\s+"
    rf"(?P<end>{NUMBER})\s*(?P<u2>{UNIT})?", re.IGNORECASE,
)
SCALAR = re.compile(
    rf"(?:(?P<bound>не менее|не более|минимум|максимум|до|at least|at most|min\.?|max\.?|[≤≥]|[<>]=)"
    rf"\s*)?(?P<number>{NUMBER})\s*(?P<unit>{UNIT})?", re.IGNORECASE,
)
MINIMUM = {"не менее", "минимум", "at least", "min", "≥", ">="}
MISSING = re.compile(
    r"\b(?:n\s*/\s*a|tbd|unknown|not\s+(?:specified|available|applicable)|"
    r"не\s+(?:указан\w*|задан\w*|определ[её]н\w*|применим\w*|извест\w*|установлен\w*)|"
    r"нет\s+(?:данных|сведений)|отсутствуют\s+данные)\b", re.IGNORECASE,
)
TEXT = re.compile(r"(?:[^\W\d_]+(?:[ /-][^\W\d_]+)*\.?|[A-Za-zА-Яа-я]{1,8}[0-9]{1,8})")
TABLE_HEADERS = {"параметр", "характеристика", "наименование", "parameter", "characteristic", "name"}


def canonical(number: Decimal) -> str:
    if not number:
        return "0"
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def convert(number: str, unit: str | None) -> tuple[Decimal, str | None]:
    symbol, scale = UNITS[unit] if unit is not None else (None, 1)
    return Decimal(number.replace(",", ".").replace("−", "-")) * Decimal(scale), symbol


def normalize(raw: str) -> tuple[dict, str | None, str] | None:
    expression = raw.removesuffix(".") if not raw.endswith("..") else raw
    bounds = FROM_TO.fullmatch(expression) or RANGE.fullmatch(expression)
    try:
        if bounds:
            left_unit, right_unit = bounds["u1"], bounds["u2"]
            low, unit = convert(bounds["start"], left_unit or right_unit)
            high, other = convert(bounds["end"], right_unit or left_unit)
            if unit == other and low <= high:
                return {"kind": "range", "minimum": canonical(low), "maximum": canonical(high)}, unit, "range"
            return None
        scalar = SCALAR.fullmatch(expression)
        if scalar:
            value, unit = convert(scalar["number"], scalar["unit"])
            bound = (scalar["bound"] or "").casefold().rstrip(".")
            limit = "minimum" if bound in MINIMUM else ("maximum" if bound else "exact")
            return {"kind": "number", "value": canonical(value)}, unit, limit
    except KeyError:
        return None
    if (TEXT.fullmatch(raw) and not MISSING.search(raw) and expression not in UNITS
            and expression.casefold() not in {"нет", "отсутствует", "неизвестно", "уточняется", "none", "na"}):
        return {"kind": "text", "value": raw}, None, "unspecified"
    return None


def parse_claim(line: str) -> tuple[str, str] | None:
    match = re.fullmatch(r"([^:=]+?)\s*[:=]\s*(.+)", line)
    if match is None:
        return None
    name, raw = match.groups()
    return name.strip(), raw.strip()


class SourceRefError(ValueError):
    """A model selection could not be tied to a unique original claim."""


def resolve_source_ref(candidate: SourceRefCandidate, refs: dict[str, Source],
                       sources: dict[str, Source]) -> Candidate:
    source = refs.get(candidate.source_ref)
    if source is None or not source.citable:
        raise SourceRefError("unknown_or_out_of_chunk_source_ref")
    text = source.text or ""
    pair = (candidate.name, candidate.raw_value)
    if source.label_id or source.kind == "cell":
        label = sources.get(source.label_id) if source.label_id else None
        if (label is None or label.kind != "cell" or source.kind != "cell"
                or source.table_id is None or source.table_id != label.table_id
                or source.row is None or source.row != label.row
                or (label.column, source.column) != (0, 1)):
            raise SourceRefError("invalid_cell_link")
        quote = text.strip()
        if (label.text or "").strip().casefold() in TABLE_HEADERS:
            raise SourceRefError("incomplete_or_header_claim")
        if ((label.text or "").strip(), quote) != pair:
            raise SourceRefError("name_or_raw_mismatch")
    else:
        matching = [line for line in map(str.strip, text.splitlines()) if parse_claim(line) == pair]
        if not matching:
            raise SourceRefError("name_or_raw_mismatch")
        if len(matching) != 1:
            raise SourceRefError("ambiguous_quote_offset")
        quote = matching[0]
    if text.find(quote, text.find(quote) + 1) >= 0:
        raise SourceRefError("ambiguous_quote_offset")
    return Candidate.model_validate({
        **candidate.model_dump(exclude={"source_ref"}), "source_id": source.id, "quote": quote,
    })


def ground(candidate: Candidate, sources: dict[str, Source]) -> ExtractedField:
    result = ExtractedField(**candidate.model_dump(round_trip=True, exclude={"normalized_value"}),
                            normalized_value=candidate.normalized_value,
                            status="rejected", quote_confirmed=False)
    source = sources.get(candidate.source_id)
    if not source or not source.citable:
        result.rejection = "unknown_or_uncitable_source"
        return result
    text = source.text or ""
    quote = candidate.quote
    start = text.find(quote)
    if start < 0:
        result.rejection = "quote_not_found"
        return result
    result.quote_confirmed = True
    if text.find(quote, start + 1) >= 0:
        result.rejection = "ambiguous_quote_offset"
        return result
    result.quote_start, result.quote_end = start, start + len(quote)
    if source.label_id:
        label = sources.get(source.label_id)
        name, raw = label.text.strip() if label else "", text.strip()
        if quote != raw or name.casefold() in TABLE_HEADERS:
            result.rejection = "incomplete_or_header_claim"
            return result
        result.label_source_id = source.label_id
    else:
        if quote.strip() != quote or quote not in {line.strip() for line in text.splitlines()}:
            result.rejection = "incomplete_claim"
            return result
        claim = parse_claim(quote)
        if not claim:
            result.rejection = "unbound_parameter"
            return result
        name, raw = claim
    if not name or not raw or (name, raw) != (candidate.name, candidate.raw_value):
        result.rejection = "name_or_raw_mismatch"
        return result
    expected = normalize(raw)
    if expected is None:
        result.rejection = "unsupported_or_missing_value"
        return result
    expected_value, unit, limit = expected
    proposed = candidate.normalized_value.model_dump()
    if expected_value["kind"] != proposed["kind"]:
        result.normalization_mismatches.append("kind")
    else:
        result.normalization_mismatches.extend(
            part for part in ("value", "minimum", "maximum") if expected_value.get(part) != proposed.get(part)
        )
    if unit != candidate.unit:
        result.normalization_mismatches.append("unit")
    if limit != candidate.limit:
        result.normalization_mismatches.append("limit")
    if result.normalization_mismatches:
        result.rejection = "normalization_mismatch"
        return result
    result.status = "verified"
    return result
