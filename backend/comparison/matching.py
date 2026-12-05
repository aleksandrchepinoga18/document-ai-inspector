"""Link exact labels within a server-configured applicability binding."""

import unicodedata
from dataclasses import dataclass
from uuid import UUID

from backend.comparison.evidence import Claim, document_claims
from backend.comparison.normalization import ValueKind
from backend.extraction.grounding import parse_claim
from backend.extraction.schemas import Source
from backend.retrieval.chunks import Anchor, Chunk


def label_key(name: str) -> str:
    return " ".join(unicodedata.normalize("NFC", name).split())


@dataclass(frozen=True)
class Binding:
    """Caller-supplied mapping hint, checked against the published manifest."""

    input_name: str
    requirement_name: str
    reference_documents: frozenset[UUID]
    kind: ValueKind

    def __post_init__(self):
        if not (label_key(self.input_name) and label_key(self.requirement_name) and self.reference_documents):
            raise ValueError("A binding requires both labels and at least one authoritative document.")
        if self.kind not in {"numeric", "identifier"}:
            raise ValueError("Unsupported comparison binding kind.")


def matching_claims(sources: dict[str, Source], label: str) -> tuple[tuple[Claim, ...], bool]:
    key = label_key(label)
    claims = tuple(claim for claim in document_claims(sources) if label_key(claim.name) == key)
    paired_labels = {source.label_id for source in sources.values() if source.citable and source.label_id}
    for source in sources.values():
        if not source.text:
            continue
        if (source.kind == "cell" and source.id not in paired_labels
                and any(label_key(line) == key for line in source.text.splitlines())):
            return claims, True
        if source.kind in {"paragraph", "heading"} and (not source.citable or source.table_id is not None):
            for line in source.text.splitlines():
                pair = parse_claim(line.strip())
                if pair and label_key(pair[0]) == key:
                    return claims, True
    return claims, False


def locates_claim(chunk: Chunk, claim: Claim) -> bool:
    target = claim.citation.anchor
    anchors = (cell.content.anchor for cell in chunk.table.cells) if chunk.kind == "table_row" and chunk.table else (
        chunk.anchor,
    )
    return any(_overlaps(anchor, target) for anchor in anchors)


def _overlaps(anchor: Anchor, target: Anchor) -> bool:
    return (anchor.source_id == target.source_id and anchor.start is not None and anchor.end is not None
            and target.start is not None and target.end is not None
            and anchor.start < target.end and target.start < anchor.end)
