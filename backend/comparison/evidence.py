"""Rebuild complete claims and citations from OOXML, independently of B1 and Qdrant."""

from dataclasses import dataclass

from backend.extraction.grounding import TABLE_HEADERS, parse_claim
from backend.extraction.schemas import ExtractedField, Source
from backend.retrieval.chunks import Anchor, SourceText


@dataclass(frozen=True)
class Claim:
    name: str
    raw_value: str
    citation: SourceText
    label: SourceText | None = None


def _citation(source: Source, text: str, offset: int) -> SourceText:
    return SourceText(Anchor(source.id, offset, offset + len(text)), text)


def _claims(source: Source, sources: dict[str, Source]):
    if not source.citable or not source.text:
        return
    if source.kind == "cell":
        label = sources.get(source.label_id)
        if label and label.text:
            name, raw = label.text.strip(), source.text.strip()
            if name.casefold() not in TABLE_HEADERS:
                yield Claim(name, raw, _citation(source, raw, len(source.text) - len(source.text.lstrip())),
                            _citation(label, name, len(label.text) - len(label.text.lstrip())))
    elif source.kind in {"paragraph", "heading"} and source.table_id is None:
        offset = 0
        for line in source.text.splitlines(keepends=True):
            quote = line.strip()
            pair = parse_claim(quote)
            if pair:
                yield Claim(*pair, _citation(source, quote, offset + len(line) - len(line.lstrip())))
            offset += len(line)


def document_claims(sources: dict[str, Source]) -> tuple[Claim, ...]:
    return tuple(claim for source in sources.values() for claim in _claims(source, sources))


def input_claim(field: ExtractedField, sources: dict[str, Source]) -> Claim | None:
    source = sources.get(field.source_id)
    if (source is None or field.ambiguous or not field.quote_confirmed or field.normalization_mismatches
            or (field.status != "verified" and field.rejection != "unsupported_or_missing_value")):
        return None
    for claim in _claims(source, sources):
        anchor = claim.citation.anchor
        if (claim.name == field.name and claim.raw_value == field.raw_value and claim.citation.text == field.quote
                and (anchor.start, anchor.end) == (field.quote_start, field.quote_end)
                and source.label_id == field.label_source_id):
            return claim
    return None
