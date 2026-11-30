"""Reproducible, entirely synthetic DOCX corpus and independent expected fields."""

import io
from dataclasses import dataclass

from docx import Document

from backend.extraction.schemas import Candidate


BODY = "word/document.xml:/w:document/w:body"


@dataclass(frozen=True)
class Case:
    id: str
    data: bytes
    gold: tuple[Candidate, ...] = ()
    mock: str = "gold"


def expected(path, name, raw, value, unit=None, limit="exact", *, cell=False):
    if isinstance(value, tuple):
        norm = {"kind": "range", "minimum": value[0], "maximum": value[1]}
    elif limit == "unspecified":
        norm = {"kind": "text", "value": value}
    else:
        norm = {"kind": "number", "value": value}
    return Candidate.model_validate(dict(
        name=name, raw_value=raw, normalized_value=norm, unit=unit,
        limit=limit, source_id=BODY + path, quote=raw if cell else f"{name}: {raw}",
    ))


def serialize(document):
    stream = io.BytesIO()
    document.save(stream)
    return stream.getvalue()


def paragraphs(*lines):
    document = Document()
    document.add_heading("Технические характеристики", level=1)
    for line in lines:
        document.add_paragraph(line)
    return serialize(document)


def corpus() -> list[Case]:
    prose = paragraphs(
        "Напряжение: не менее 0,22 кВ", "Ток: ≤ 250 мА", "Мощность: 1.5 kW",
        "Частота: 50–60 Гц", "Режим: непрерывный", "Степень защиты: IP54",
    )
    table = Document()
    table.add_heading("Параметры питания", level=1)
    grid = table.add_table(rows=0, cols=2)
    for label, value in [
        ("Параметр", "Значение"), ("Напряжение", "от 220 В до 0,24 kV"), ("Частота", "0.05 kHz"),
        ("Мощность", "не указана"), ("Ток", ""), ("Режим", "резервный"),
    ]:
        left, right = grid.add_row().cells
        left.text, right.text = label, value
    complex_doc = Document()
    outer = complex_doc.add_table(rows=2, cols=2)
    outer.cell(0, 0).merge(outer.cell(0, 1)).text = "Мощность: 10 W"
    nested = outer.cell(1, 0).add_table(rows=1, cols=2)
    nested.cell(0, 0).text = "Частота"
    nested.cell(0, 1).text = "60 Hz"
    conflict = (
        expected("/w:p[2]", "Напряжение", "220 V", "220", "V"),
        expected("/w:p[3]", "Напряжение", "230 В", "230", "V"),
    )
    single = (expected("/w:p[2]", "Напряжение", "220 V", "220", "V"),)
    single_doc = paragraphs("Напряжение: 220 V")
    return [
        Case("prose", prose, (
            expected("/w:p[2]", "Напряжение", "не менее 0,22 кВ", "220", "V", "minimum"),
            expected("/w:p[3]", "Ток", "≤ 250 мА", "0.25", "A", "maximum"),
            expected("/w:p[4]", "Мощность", "1.5 kW", "1500", "W"),
            expected("/w:p[5]", "Частота", "50–60 Гц", ("50", "60"), "Hz", "range"),
            expected("/w:p[6]", "Режим", "непрерывный", "непрерывный", limit="unspecified"),
            expected("/w:p[7]", "Степень защиты", "IP54", "IP54", limit="unspecified"),
        )),
        Case("table", serialize(table), (
            expected("/w:tbl/w:tr[2]/w:tc[2]", "Напряжение", "от 220 В до 0,24 kV",
                     ("220", "240"), "V", "range", cell=True),
            expected("/w:tbl/w:tr[3]/w:tc[2]", "Частота", "0.05 kHz", "50", "Hz", cell=True),
            expected("/w:tbl/w:tr[6]/w:tc[2]", "Режим", "резервный", "резервный",
                     limit="unspecified", cell=True),
        )),
        Case("complex_table", serialize(complex_doc), (
            expected("/w:tbl/w:tr[1]/w:tc/w:p", "Мощность", "10 W", "10", "W"),
            expected("/w:tbl/w:tr[2]/w:tc[1]/w:tbl/w:tr/w:tc[2]", "Частота", "60 Hz", "60",
                     "Hz", cell=True),
        )),
        Case("conflict", paragraphs("Напряжение: 220 V", "Напряжение: 230 В"), conflict),
        Case("absent", paragraphs("Частота: не указана", "Ток: —", "Режим: TBD")),
        Case("invalid_document", b"not a DOCX", mock="invalid_document"),
        Case("invalid_json", single_doc, single, "invalid_json"),
        Case("invalid_schema", single_doc, single, "invalid_schema"),
        Case("invented_evidence", single_doc, single, "invented_evidence"),
        Case("provider_error", single_doc, single, "provider_error"),
    ]
