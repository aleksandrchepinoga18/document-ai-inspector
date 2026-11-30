"""Project Docling structure onto stable, independently readable OOXML anchors."""

from collections import Counter, defaultdict
from io import BytesIO

from docx.oxml.ns import qn

from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.documents.parser import ParsedDocument, element_id, parse_document
from backend.documents.security import validate_docx
from backend.extraction.schemas import Parser, Source


def original_sources(parsed: ParsedDocument) -> tuple[list[Source], list[str]]:
    sources: list[Source] = []
    section = parsed.elements[0].id
    paragraphs = {item.id: item for item in parsed.elements if item.kind in {"heading", "paragraph"}}
    notes = {feature.feature for feature in parsed.unsupported}
    unsafe_paragraph = (
        ".//w:ins | .//w:del | .//w:moveFrom | .//w:moveTo | .//w:fldSimple | "
        ".//w:fldChar | .//w:drawing | .//w:pict | .//w:object | .//w:sdt | "
        ".//w:altChunk | .//*[local-name()='oMath']"
    )

    def add(node, kind, **metadata):
        source = Source(id=element_id(node), order=len(sources), section_id=section,
                        kind=kind, **metadata)
        sources.append(source)
        return source

    def walk(container, table_id=None, row=None, column=None, *, inline=True):
        nonlocal section
        location = dict(table_id=table_id, row=row, column=column)
        for node in container:
            if node.tag == qn("w:p"):
                item = paragraphs[element_id(node)]
                if item.kind == "heading" and table_id is None:
                    section = item.id
                add(node, item.kind, text=item.text,
                    citable=inline and bool(item.text.strip()) and not node.xpath(unsafe_paragraph),
                    **location)
            elif node.tag == qn("w:tbl"):
                table = add(node, "table", **location)
                rows = list(node.iterchildren(qn("w:tr")))
                grid = node.find(qn("w:tblGrid"))
                grid_width = len(grid) if grid is not None else 0
                # Only rectangular two-column tables establish label/value relations.
                paired = grid_width == 2 and bool(rows) and not node.xpath(
                    ".//w:gridSpan | .//w:vMerge | .//w:hMerge | .//w:gridBefore | .//w:gridAfter | "
                    "./w:sdt | ./w:tr/w:sdt | ./w:tr/w:ins | ./w:tr/w:del"
                ) and all(len(list(tr.iterchildren(qn("w:tc")))) == 2 for tr in rows)
                for row_index, tr in enumerate(rows):
                    header = bool(tr.xpath("./w:trPr/w:tblHeader[not(@w:val='0' or @w:val='false' or @w:val='off')]"))
                    label = None
                    for column_index, tc in enumerate(tr.iterchildren(qn("w:tc"))):
                        ps = list(tc.iterchildren(qn("w:p")))
                        simple = (len(ps) == 1 and not ps[0].xpath(unsafe_paragraph)
                                  and all(child.tag in {qn("w:p"), qn("w:tcPr")} for child in tc))
                        cell = add(
                            tc, "cell", table_id=table.id, row=row_index, column=column_index,
                            text="\n".join(paragraphs[element_id(p)].text for p in ps),
                            label_id=label.id if paired and not header and simple and label and label.text.strip()
                            else None,
                        )
                        cell.citable = bool(cell.label_id and cell.text.strip())
                        label = cell if column_index == 0 and simple else None
                        walk(tc, table.id, row_index, column_index, inline=not cell.citable)

    walk(parsed.document.element.body)
    return sources, sorted(notes)


def convert_docling(data: bytes):
    try:
        from docling.datamodel.base_models import ConversionStatus, DocumentStream, InputFormat
        from docling.document_converter import DocumentConverter
    except ImportError as exc:
        raise DocumentError("docling_unavailable", "Install requirements-b1.txt to use Docling.") from exc
    converter = DocumentConverter(allowed_formats=[InputFormat.DOCX])
    result = converter.convert(DocumentStream(name="input.docx", stream=BytesIO(data)),
                               raises_on_error=False)
    if result.status not in {ConversionStatus.SUCCESS, ConversionStatus.PARTIAL_SUCCESS}:
        raise DocumentError("docling_conversion_failed", "Docling could not convert the DOCX.")
    return result.document, result.status == ConversionStatus.PARTIAL_SUCCESS


def align_docling(sources: list[Source], document) -> list[str]:
    # Local Docling references can support structural diagnostics, never ground evidence.
    original_text_counts = Counter(
        s.text for s in sources if s.kind in {"paragraph", "heading"} and s.text
    )
    texts = defaultdict(list)
    tables = defaultdict(list)
    for item, _ in document.iterate_items():
        if item.label.value == "table":
            table = item.data
            signature = tuple(sorted(
                (c.start_row_offset_idx, c.start_col_offset_idx, c.text) for c in table.table_cells
            ))
            if (len(signature) == table.num_rows * table.num_cols
                    and all(c.row_span == c.col_span == 1 for c in table.table_cells)):
                tables[signature].append(item.self_ref)
        elif getattr(item, "text", None):
            texts[item.text].append(item)

    cells_by_table = defaultdict(list)
    for source in sources:
        if source.kind == "cell":
            cells_by_table[source.table_id].append(source)
    signatures = {
        table_id: tuple((s.row, s.column, s.text) for s in cells)
        for table_id, cells in cells_by_table.items()
    }
    counts = Counter(signatures.values())
    missed = 0
    for source in sources:
        if source.kind == "table":
            signature = signatures.get(source.id)
            hits = tables.get(signature, ())
            if len(hits) == counts[signature] == 1:
                source.docling_ref = hits[0]
                for cell in cells_by_table[source.id]:
                    cell.docling_ref = f"{hits[0]}@{cell.row},{cell.column}"
            else:
                missed += 1
        elif source.kind in {"heading", "paragraph"} and source.table_id is None and source.text:
            hits = texts.get(source.text, ())
            if len(hits) == original_text_counts[source.text] == 1:
                item = hits[0]
                source.docling_ref = item.self_ref
                if item.label.value in {"title", "section_header"}:
                    source.kind = "heading"
            else:
                missed += 1
    section = sources[0].section_id if sources else None
    for source in sources:
        if source.kind == "heading" and source.table_id is None:
            section = source.id
        source.section_id = section
    return [f"docling_unaligned_blocks:{missed}"] if missed else []


def load_sources(data: bytes, settings: Settings, parser: Parser) -> tuple[list[Source], list[str]]:
    validate_docx(data, settings)
    parsed = parse_document(data)
    sources, notes = original_sources(parsed)
    if parser == "docling":
        # Docling's DrawingML path can invoke a document renderer. B1 only needs text.
        if {"drawing", "embedded_object"} & set(notes):
            notes.append("docling_skipped_graphics")
        # Docling advances the cell cursor by gridSpan. Invalid spans can stall
        # that loop or cause python-docx to expand a tiny XML cell excessively.
        elif any(not span.isascii() or not span.isdecimal() or len(span) > 3 or not 1 <= int(span) <= 256
                 for span in parsed.document.element.body.xpath(".//w:gridSpan/@w:val")):
            notes.append("docling_skipped_invalid_grid_span")
        else:
            try:
                document, partial = convert_docling(data)
                notes.extend(align_docling(sources, document))
                if partial:
                    notes.append("docling_partial_conversion")
            except DocumentError:
                raise
            except Exception as exc:
                raise DocumentError("docling_conversion_failed", "Docling could not convert the DOCX.") from exc
    return sources, notes
