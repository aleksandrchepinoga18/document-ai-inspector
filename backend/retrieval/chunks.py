"""Reproducible, source-anchored chunks from an approved reference version."""

import json
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from docx.oxml.ns import qn
from lxml import etree

from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.documents.parser import ParsedDocument, element_id, parse_document
from backend.documents.security import validate_docx
from backend.extraction.schemas import Source
from backend.extraction.sources import original_sources
from backend.references.models import DocumentVersion, Extraction
from backend.references.storage import OriginalStorage, sha256


PARSER_VERSION = "c1-ooxml-v1"
CHUNKER_VERSION = "c2-chunks-v1"
DEFAULT_MAX_CHARS = 1200
_CONTEXT_CHARS = 160
ChunkKind = Literal["paragraph", "table_row", "parameter"]


@dataclass(frozen=True)
class Anchor:
    """Part-qualified XPath with optional half-open Unicode character offsets."""

    source_id: str
    start: int | None = None
    end: int | None = None


@dataclass(frozen=True)
class SourceText:
    anchor: Anchor
    text: str


@dataclass(frozen=True)
class TableCell:
    column: int
    content: SourceText
    header: SourceText | None = None


@dataclass(frozen=True)
class TableContext:
    table_id: str
    row: int
    is_header: bool | None
    cells: tuple[TableCell, ...] = ()
    column: int | None = None


@dataclass(frozen=True)
class ParameterContext:
    extraction_id: UUID
    parameter_id: UUID
    evidence_id: UUID
    name: str
    label: SourceText | None


@dataclass(frozen=True)
class Chunk:
    chunk_id: UUID
    document_id: UUID
    version_id: UUID
    source_hash: str
    kind: ChunkKind
    text: str
    anchor: Anchor
    section: tuple[SourceText, ...]
    table: TableContext | None = None
    parameter: ParameterContext | None = None
    parser_version: str = PARSER_VERSION
    chunker_version: str = CHUNKER_VERSION


def _spans(text: str, limit: int) -> Iterator[tuple[int, int]]:
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        if end < len(text) and not text[end].isspace():
            end = next((i + 1 for i in range(end - 1, start, -1) if text[i].isspace()), end)
        if text[start:end].strip():
            yield start, end
        start = end


def _excerpt(source: Source, limit: int) -> SourceText:
    text = (source.text or "")[:min(limit, _CONTEXT_CHARS)]
    return SourceText(Anchor(source.id, 0, len(text)), text)


def _sections(parsed: ParsedDocument, sources: list[Source], limit: int) -> dict[str, tuple[SourceText, ...]]:
    levels = {item.id: item.heading_level for item in parsed.elements if item.heading_level is not None}
    path: list[tuple[int, SourceText]] = []
    sections = {}
    for source in sources:
        if source.kind != "heading" or source.table_id is not None:
            continue
        level = levels[source.id]
        while path and path[-1][0] >= level:
            path.pop()
        if source.citable:
            path.append((level, _excerpt(source, limit)))
        sections[source.id] = tuple(heading for _, heading in path)
    return sections


def _column_headers(
    table: etree._Element, rows: list[etree._Element], header_rows: set[int],
    cells: dict[int, list[Source]], limit: int,
) -> dict[int, SourceText]:
    # Physical cell counts alone do not prove that the columns line up.
    if header_rows != {0} or table.xpath(
        ".//w:gridSpan | .//w:vMerge | .//w:hMerge | .//w:gridBefore | .//w:gridAfter | .//w:tbl"
        " | .//w:ins | .//w:del | .//w:moveFrom | .//w:moveTo | .//w:sdt | .//w:customXml | .//w:altChunk"
    ):
        return {}
    grid = table.find(qn("w:tblGrid"))
    width = len(grid.findall(qn("w:gridCol"))) if grid is not None else 0
    if not width or any(len(cells.get(row, ())) != width for row in range(len(rows))):
        return {}
    return {cell.column: _excerpt(cell, limit) for cell in cells[0] if cell.text and cell.text.strip()}


def _row_fragments(cells: list[Source], headers: dict[int, SourceText], limit: int) -> Iterator[tuple[TableCell, ...]]:
    group: list[TableCell] = []
    size = 0
    for source in cells:
        text = source.text or ""
        for start, end in _spans(text, limit):
            if group and size + 1 + end - start > limit:
                yield tuple(group)
                group = []
                size = 0
            size += (1 if group else 0) + end - start
            content = SourceText(Anchor(source.id, start, end), text[start:end])
            group.append(TableCell(source.column, content, headers.get(source.column)))
    if group:
        yield tuple(group)


def _chunk(
    version: DocumentVersion, kind: ChunkKind, text: str, anchor: Anchor, section: tuple[SourceText, ...],
    *, table: TableContext | None = None, parameter: ParameterContext | None = None,
) -> Chunk:
    identity = [
        PARSER_VERSION, CHUNKER_VERSION, str(version.id), version.sha256, kind, anchor.source_id, anchor.start, anchor.end,
        [(a.source_id, a.start, a.end) for a in (cell.content.anchor for cell in table.cells)] if table else [],
        str(parameter.parameter_id) if parameter else None,
    ]
    chunk_id = uuid5(NAMESPACE_URL, json.dumps(identity, ensure_ascii=False, separators=(",", ":")))
    return Chunk(chunk_id, version.document_id, version.id, version.sha256, kind, text, anchor, section, table, parameter)


def _table_chunks(
    version: DocumentVersion, table: etree._Element, section: tuple[SourceText, ...],
    cells: dict[int, list[Source]], limit: int,
) -> Iterator[Chunk]:
    table_id = element_id(table)
    rows = table.findall(qn("w:tr"))
    header_rows = {
        index for index, row in enumerate(rows)
        if row.xpath("./w:trPr/w:tblHeader[not(@w:val='0' or @w:val='false' or @w:val='off')]")
    }
    headers = _column_headers(table, rows, header_rows, cells, limit)
    for index, row in enumerate(rows):
        for group in _row_fragments(cells.get(index, []), {} if index in header_rows else headers, limit):
            context = TableContext(table_id, index, index in header_rows, group)
            text = "\t".join(cell.content.text for cell in group)
            yield _chunk(version, "table_row", text, Anchor(element_id(row)), section, table=context)


def _parameter_chunks(
    version: DocumentVersion, extraction: Extraction, sources: dict[str, Source],
    sections: dict[str, tuple[SourceText, ...]], limit: int,
) -> Iterator[Chunk]:
    for parameter in sorted(extraction.parameters, key=lambda item: (item.position, item.id)):
        if parameter.verification_status != "verified" or parameter.ambiguous:
            continue
        evidence = parameter.evidence
        if (evidence is None or evidence.grounding_status != "verified" or evidence.parameter_id != parameter.id
                or parameter.version_id != version.id or parameter.extraction_id != extraction.id):
            continue
        source = sources.get(evidence.source_id)
        start, end = evidence.quote_start, evidence.quote_end
        if (source is None or not source.citable or not source.text or not 0 <= start < end <= len(source.text)
                or source.text[start:end] != evidence.quote or evidence.label_source_id != source.label_id):
            continue
        label = sources.get(source.label_id)
        context = ParameterContext(
            extraction.id, parameter.id, evidence.id, parameter.name, _excerpt(label, limit) if label else None,
        )
        table = (
            TableContext(source.table_id, source.row, None, column=source.column)
            if source.table_id is not None else None
        )
        for first, last in _spans(evidence.quote, limit):
            yield _chunk(version, "parameter", evidence.quote[first:last], Anchor(source.id, start + first, start + last),
                         sections.get(source.section_id, ()), table=table, parameter=context)


def build_chunks(
    version: DocumentVersion, storage: OriginalStorage, settings: Settings, *,
    extraction: Extraction | None = None, max_chars: int = DEFAULT_MAX_CHARS,
) -> tuple[Chunk, ...]:
    """Build chunks from a trusted C1 version and its optional selected B1 snapshot."""
    if not 1 <= max_chars <= DEFAULT_MAX_CHARS:
        raise ValueError(f"max_chars must be between 1 and {DEFAULT_MAX_CHARS}")
    if version.status != "approved":
        raise DocumentError("reference_version_not_approved", "Для индексации требуется утверждённая версия.", 409)
    if extraction is not None and extraction.version_id != version.id:
        raise DocumentError("reference_extraction_mismatch", "Снимок B1 относится к другой версии.", 409)
    data = storage.read(version.storage_key, version.sha256, version.size_bytes)
    if len(data) != version.size_bytes or sha256(data) != version.sha256:
        raise DocumentError("reference_integrity", "Размер или хеш оригинала не совпадает.", 500)
    validate_docx(data, settings)
    parsed = parse_document(data)
    sources, _ = original_sources(parsed)
    sections = _sections(parsed, sources, max_chars)
    cells = defaultdict(lambda: defaultdict(list))
    for source in sources:
        if source.kind == "cell":
            cells[source.table_id][source.row].append(source)
    chunks = []
    for source in sources:
        section = sections.get(source.section_id, ())
        if source.kind == "table":
            chunks.extend(_table_chunks(version, parsed.node_map[source.id], section, cells[source.id], max_chars))
        elif source.kind in {"heading", "paragraph"} and source.table_id is None and source.citable:
            text = source.text or ""
            for start, end in _spans(text, max_chars):
                chunks.append(_chunk(version, "paragraph", text[start:end], Anchor(source.id, start, end), section))
    if extraction is not None and extraction.usable and extraction.status in {"completed", "partial"}:
        chunks.extend(_parameter_chunks(version, extraction, {s.id: s for s in sources}, sections, max_chars))
    return tuple(chunks)
