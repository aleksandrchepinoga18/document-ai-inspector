from io import BytesIO
from unittest.mock import Mock
from uuid import uuid4

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.documents.parser import parse_document
from backend.extraction.sources import original_sources
from backend.references.models import DocumentVersion, ExtractedParameter, Extraction, ParameterEvidence
from backend.references.storage import LocalOriginalStorage, sha256
from backend.retrieval import chunks


def serialize(document):
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def mark_header(row):
    row._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))


@pytest.fixture
def technical_reference(tmp_path):
    document = Document()
    document.add_heading("Технические требования", 1)
    document.add_heading("Исполнение", 2)
    document.add_paragraph("ГОСТ 12.2.007.0-75 · М12×1,5 · IP67")
    document.add_paragraph("ГОСТ 12.2.007.0-75 · М12×1,5 · IP67")
    document.add_paragraph(" \t ")
    table = document.add_table(rows=2, cols=2)
    mark_header(table.rows[0])
    table.cell(0, 0).text = "Параметр"
    table.cell(0, 1).text = "Значение"
    table.cell(1, 0).text = "Защита"
    table.cell(1, 1).text = "IP67"
    return save_reference(tmp_path, document)


def save_reference(tmp_path, document):
    data = serialize(document)
    digest = sha256(data)
    storage = LocalOriginalStorage(tmp_path / "originals")
    version = DocumentVersion(
        id=uuid4(), document_id=uuid4(), status="approved", sha256=digest, size_bytes=len(data),
        storage_key=storage.put(data, digest),
    )
    return version, storage, data


def resolve(parsed, anchor):
    part, xpath = anchor.source_id.split(":", 1)
    assert part == "word/document.xml"
    node, = parsed.document.element.getroottree().xpath(xpath, namespaces=parsed.document.element.nsmap)
    return node


def test_stable_ids_and_verbatim_designations_without_b1(technical_reference, monkeypatch):
    version, storage, _ = technical_reference
    docling = Mock(side_effect=AssertionError("Docling is outside this chunker"))
    monkeypatch.setattr("backend.extraction.sources.convert_docling", docling)
    settings = Settings(_env_file=None)
    first = chunks.build_chunks(version, storage, settings)
    assert first == chunks.build_chunks(version, storage, settings)
    assert len({chunk.chunk_id for chunk in first}) == len(first)
    repeated = [chunk for chunk in first if "ГОСТ" in chunk.text]
    assert [chunk.text for chunk in repeated] == ["ГОСТ 12.2.007.0-75 · М12×1,5 · IP67"] * 2
    assert [heading.text for heading in repeated[0].section] == ["Технические требования", "Исполнение"]
    assert {chunk.kind for chunk in first} == {"paragraph", "table_row"}
    assert all(chunk.text.strip() and chunk.source_hash == version.sha256 for chunk in first)
    assert all(chunk.parser_version and chunk.chunker_version for chunk in first)
    version.id = uuid4()
    assert {item.chunk_id for item in first}.isdisjoint(
        item.chunk_id for item in chunks.build_chunks(version, storage, settings)
    )
    docling.assert_not_called()


def test_xpath_anchors_resolve_and_table_headers_follow_explicit_columns(technical_reference):
    version, storage, data = technical_reference
    parsed = parse_document(data)
    sources = {item.id: item for item in original_sources(parsed)[0]}
    result = chunks.build_chunks(version, storage, Settings(_env_file=None))
    for chunk in result:
        if chunk.kind == "paragraph":
            assert resolve(parsed, chunk.anchor).tag == qn("w:p")
            source = sources[chunk.anchor.source_id]
            assert source.text[chunk.anchor.start:chunk.anchor.end] == chunk.text
        else:
            row = resolve(parsed, chunk.anchor)
            assert row.tag == qn("w:tr")
            for entry in chunk.table.cells:
                cell = resolve(parsed, entry.content.anchor)
                assert cell.getparent() == row
                assert row.findall(qn("w:tc"))[entry.column] == cell
                if entry.header is not None:
                    assert resolve(parsed, entry.header.anchor).getparent() == row.getprevious()
    row = next(chunk for chunk in result if chunk.text == "Защита\tIP67")
    assert [cell.header.text for cell in row.table.cells] == ["Параметр", "Значение"]


def test_source_hash_changes_ids_even_when_visible_content_is_unchanged(technical_reference, tmp_path):
    first, storage, data = technical_reference
    document = Document(BytesIO(data))
    document.core_properties.comments = "Different package metadata"
    second, other_storage, _ = save_reference(tmp_path, document)
    second.id, second.document_id = first.id, first.document_id
    settings = Settings(_env_file=None)
    left = chunks.build_chunks(first, storage, settings)
    right = chunks.build_chunks(second, other_storage, settings)
    assert first.sha256 != second.sha256
    assert [(item.text, item.anchor) for item in left] == [(item.text, item.anchor) for item in right]
    assert {item.chunk_id for item in left}.isdisjoint(item.chunk_id for item in right)


@pytest.mark.parametrize("layout", ["horizontal", "vertical", "unmarked"])
def test_complex_or_unmarked_tables_have_no_inferred_column_headers(tmp_path, layout):
    document = Document()
    table = document.add_table(rows=3, cols=2)
    if layout != "unmarked":
        mark_header(table.rows[0])
    table.cell(0, 0).text = "Параметр"
    table.cell(0, 1).text = "Значение"
    table.cell(1, 0).text = "М12×1,5"
    if layout == "horizontal":
        table.cell(1, 0).merge(table.cell(1, 1))
    elif layout == "vertical":
        table.cell(1, 0).merge(table.cell(2, 0))
    table.cell(2, 1).text = "IP67"
    version, storage, data = save_reference(tmp_path, document)
    result = chunks.build_chunks(version, storage, Settings(_env_file=None))
    parsed = parse_document(data)
    assert sum(chunk.text.count("М12×1,5") for chunk in result) == 1
    assert all(cell.header is None for chunk in result for cell in chunk.table.cells)
    for chunk in result:
        row = resolve(parsed, chunk.anchor)
        assert all(resolve(parsed, cell.content.anchor).getparent() == row for cell in chunk.table.cells)


def test_chunk_size_and_anchors_for_long_paragraphs_and_rows(tmp_path):
    document = Document()
    text = "x" * 50 + " М12×1,5 IP67"
    document.add_paragraph(text)
    row = document.add_table(rows=1, cols=2).rows[0]
    row.cells[0].text = text
    row.cells[1].text = "ГОСТ"
    version, storage, data = save_reference(tmp_path, document)
    parsed = parse_document(data)
    result = chunks.build_chunks(version, storage, Settings(_env_file=None), max_chars=16)
    assert max(len(item.text) for item in result) == 16
    assert len({item.chunk_id for item in result}) == len(result)
    assert "".join(item.text for item in result if item.kind == "paragraph") == text
    assert "".join(cell.content.text for item in result if item.table for cell in item.table.cells
                   if cell.column == 0) == text
    assert any("М12×1,5" in item.text for item in result)
    assert all(resolve(parsed, item.anchor) is not None for item in result)


def b1_snapshot(version, data):
    source = next(s for s in original_sources(parse_document(data))[0] if s.kind == "cell" and s.text == "IP67")
    extraction_id, parameter_id, evidence_id = uuid4(), uuid4(), uuid4()
    evidence = ParameterEvidence(
        id=evidence_id, parameter_id=parameter_id, source_id=source.id, label_source_id=source.label_id,
        quote="IP67", quote_start=0, quote_end=4, grounding_status="verified",
    )
    parameter = ExtractedParameter(
        id=parameter_id, version_id=version.id, extraction_id=extraction_id, position=0, name="Защита",
        verification_status="verified", ambiguous=False, evidence=evidence,
    )
    return Extraction(id=extraction_id, version_id=version.id, status="partial", usable=True, parameters=[parameter])


def test_b1_chunk_carries_verified_quote_and_snapshot_links(technical_reference):
    version, storage, data = technical_reference
    snapshot = b1_snapshot(version, data)
    settings = Settings(_env_file=None)
    result = chunks.build_chunks(version, storage, settings, extraction=snapshot)
    assert result == chunks.build_chunks(version, storage, settings, extraction=snapshot)
    item, = (chunk for chunk in result if chunk.kind == "parameter")
    assert item.text == "IP67"
    assert (item.anchor.start, item.anchor.end) == (0, 4)
    parameter = snapshot.parameters[0]
    assert item.anchor.source_id == parameter.evidence.source_id
    assert (item.parameter.extraction_id, item.parameter.parameter_id, item.parameter.evidence_id) == (
        snapshot.id, parameter.id, parameter.evidence.id,
    )
    assert item.parameter.label.anchor.source_id == parameter.evidence.label_source_id
    assert item.parameter.label.text == "Защита"
    assert (item.table.row, item.table.column) == (1, 1)


@pytest.mark.parametrize("bad_evidence", ["ambiguous", "wrong_quote", "wrong_label", "unusable"])
def test_unfit_b1_does_not_affect_text_or_table_chunks(technical_reference, bad_evidence):
    version, storage, data = technical_reference
    snapshot = b1_snapshot(version, data)
    parameter = snapshot.parameters[0]
    if bad_evidence == "ambiguous":
        parameter.ambiguous = True
    elif bad_evidence == "wrong_quote":
        parameter.evidence.quote = "IP68"
    elif bad_evidence == "wrong_label":
        parameter.evidence.label_source_id = parameter.evidence.source_id
    else:
        snapshot.usable = False
    settings = Settings(_env_file=None)
    assert chunks.build_chunks(version, storage, settings, extraction=snapshot) == chunks.build_chunks(
        version, storage, settings
    )


@pytest.mark.parametrize("status", ["draft", "archived"])
def test_only_approved_versions_are_read(technical_reference, status):
    version, _, _ = technical_reference
    version.status = status
    store = Mock()
    with pytest.raises(DocumentError) as error:
        chunks.build_chunks(version, store, Settings(_env_file=None))
    assert error.value.code == "reference_version_not_approved"
    store.read.assert_not_called()


def test_source_hash_mismatch_is_rejected_before_parsing(technical_reference, monkeypatch):
    version, _, data = technical_reference
    store = Mock()
    store.read.return_value = b"!" + data[1:]
    parse = Mock()
    monkeypatch.setattr(chunks, "parse_document", parse)
    with pytest.raises(DocumentError) as error:
        chunks.build_chunks(version, store, Settings(_env_file=None))
    assert error.value.code == "reference_integrity"
    parse.assert_not_called()


def test_snapshot_from_another_version_is_rejected_before_reading_original(technical_reference):
    version, _, data = technical_reference
    snapshot = b1_snapshot(version, data)
    snapshot.version_id = uuid4()
    store = Mock()
    with pytest.raises(DocumentError) as error:
        chunks.build_chunks(version, store, Settings(_env_file=None), extraction=snapshot)
    assert error.value.code == "reference_extraction_mismatch"
    store.read.assert_not_called()
