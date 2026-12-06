import json
from datetime import datetime, timezone
from io import BytesIO
from uuid import uuid4

import pytest
from docx import Document
from docx.oxml import OxmlElement
from pydantic import ValidationError

from backend.comparison.catalog import Manifest, Requirement
from backend.comparison.profiles import ProfileInfo
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.documents.parser import parse_document
from backend.extraction.sources import original_sources
from backend.references.service import Identity
from backend.references.storage import sha256
from backend.retrieval.policy import EligibleVersion, RetrievalCriteria
from backend.rule_engine import compile_program, evaluate_program
from backend.rule_engine import admission
from backend.rule_engine import document_set as sources_adapter
from backend.rule_engine.document_set import (
    DocumentInput, DocumentPin, DocumentSet, DocumentSlot, FieldSelection, TableSelection, evaluate_document_set,
)
from backend.rule_engine.document_validators import DOCUMENT_REGISTRY


def spec(rule_id, validator, inputs, parameters=None, **extra):
    return {"id": rule_id, "validator": f"core.{validator}", "validator_version": 1,
            "inputs": inputs, "parameters": parameters or {}, **extra}


def program(*rules, profile="fixture"):
    return compile_program(json.dumps({"schema_version": 1, "profile_id": profile, "profile_revision": 1,
                                       "rules": rules}).encode(), DOCUMENT_REGISTRY)


@pytest.fixture
def packet():
    org, project = uuid4(), uuid4()
    settings = Settings(_env_file=None)

    def slot(alias, fields=(), rows=None, *, reference=False, merge=False):
        source = Document()
        selectors = []
        for field, raw, data_type in fields:
            selectors.append(FieldSelection(name=field, label=field, data_type=data_type))
            if raw is not None:
                source.add_paragraph(f"{field}: {raw}")
        if rows is not None:
            table = source.add_table(rows=1, cols=4)
            table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
            for cell, label in zip(table.rows[0].cells, ("ID", "Qty", "Rate", "Line"), strict=True):
                cell.text = label
            for line in rows:
                for cell, raw in zip(table.add_row().cells, line, strict=True):
                    cell.text = raw
            if merge:
                table.cell(1, 0).merge(table.cell(1, 1))
        out = BytesIO()
        source.save(out)
        original = out.getvalue()
        pin = DocumentPin(document_id=uuid4(), version_id=uuid4(), revision="r1", source_hash=sha256(original),
                          organization_id=org, project_id=project)
        tables = ()
        if rows is not None:
            table_ref, = [item.id for item in original_sources(parse_document(original))[0] if item.kind == "table"]
            columns = tuple(FieldSelection(name=label.lower(), label=label, data_type=kind)
                            for label, kind in (("ID", "identifier"), ("Qty", "decimal"),
                                                ("Rate", "decimal"), ("Line", "decimal")))
            tables = (TableSelection(name="items", source_id=table_ref, columns=columns),)
        return DocumentSlot(alias=alias, document_type=f"type-{alias}", role=f"role-{alias}",
                            purpose="reference" if reference else "subject", expected=pin,
                            document=DocumentInput(pin=pin, original=original), fields=tuple(selectors), tables=tables)

    def bundle(*slots):
        return DocumentSet(organization_id=org, project_id=project, slots=slots)

    def run(compiled, *slots):
        report = evaluate_document_set(compiled, bundle(*slots), settings)
        return {result.rule_id: result.decision for result in report.evaluation.results}, report

    return slot, bundle, run, settings


def test_procurement_table_order_link_and_power_of_attorney(packet):
    slot, _, run, _ = packet
    specification = slot("specification", (("number", "SPEC-7", "identifier"),), [
        ("A-1", "2", "3,25", "6,50"), ("A-2", "1", "3,50", "3,50"),
    ])
    order = slot("order", (("number", "PO-45", "identifier"),), [
        ("A-1", "2", "3,25", "6,50"), ("A-2", "1", "3,50", "3,50"),
    ])
    invoice = slot("invoice", (("order", "PO-45", "identifier"), ("total", "10", "decimal"),
                               ("date", "2026-03-10", "date")), [
        ("A-2", "1", "3.50", "3.50"), ("A-1", "2", "3.25", "6.50"),
    ])
    authorization = slot("authorization", (("start", "2026-01-01", "date"), ("end", "2026-06-30", "date")))
    annex = slot("annex").model_copy(update={"document": None})
    compiled = program(
        spec("spec_rows", "table_compare", ["specification.__table.items", "order.__table.items"],
             {"key": "id", "columns": ["qty", "rate", "line"]}),
        spec("spec_present", "require_document", ["specification.__document"]),
        spec("links", "link", ["invoice.order", "order.number"]),
        spec("rows", "table_compare", ["order.__table.items", "invoice.__table.items"],
             {"key": "id", "columns": ["qty", "rate", "line"]}),
        spec("totals", "table_total", ["invoice.__table.items", "invoice.total"],
             {"key": "id", "amount": "line", "quantity": "qty", "unit_price": "rate"}),
        spec("valid_on", "range", ["invoice.date", "authorization.start", "authorization.end"]),
        spec("appended", "require_document", ["annex.__document"]),
        spec("blocked", "require_field", ["invoice.total"], depends_on=["appended"]),
    )
    results, report = run(compiled, specification, order, invoice, authorization, annex)
    assert {key: item.status for key, item in results.items()} == dict(
        spec_rows="match", spec_present="match", links="match", rows="match", totals="match", valid_on="match",
        appended="unknown", blocked="unknown",
    )
    assert report.unavailable["annex.__document"] == "missing_document"
    assert report.expected_documents["annex"] == annex.expected
    total = report.evidence["invoice.total"]
    assert total.pin == invoice.expected and total.normalized.interval.low == 10
    assert total.citations[0].text == "total: 10"
    assert report.evidence["invoice.__table.items"].rows[1].cells["line"].citations[0].text == "6.50"
    assert report.rule_inputs["totals"] == ("invoice.__table.items", "invoice.total")
    assert report.model_dump(mode="json") == run(
        compiled, specification, order, invoice, authorization, annex,
    )[1].model_dump(mode="json")


@pytest.mark.parametrize(("rows", "merge", "reason"), [
    ([("A-1", "2", "3", "6"), ("A-1", "2", "3", "6")], False, "duplicate_row_id"),
    ([("A-2", "2", "3", "6")], False, "missing_corresponding_rows"),
    ([("A-1", "2", "3", "")], False, "missing_row_value"),
    ([("A-1", "2", "3", "7")], False, "table_row_conflict"),
    ([("A-1", "2", "3", "6")], True, "missing_fact"),
])
def test_ambiguous_missing_or_conflicting_table_positions(packet, rows, merge, reason):
    slot, _, run, _ = packet
    results, _ = run(program(spec("rows", "table_compare", ["a.__table.items", "b.__table.items"],
                                  {"key": "id", "columns": ["line"]})),
                     slot("a", rows=[("A-1", "2", "3", "6")]), slot("b", rows=rows, merge=merge))
    assert results["rows"].reason == reason
    assert results["rows"].status == ("mismatch" if reason == "table_row_conflict" else "unknown")


def test_total_rejects_bad_line_even_when_reported_sum_agrees(packet):
    slot, _, run, _ = packet
    invoice = slot("invoice", (("total", "7", "decimal"),), rows=[("A-1", "2", "3", "7")])
    results, _ = run(program(spec("totals", "table_total", ["invoice.__table.items", "invoice.total"],
                                  {"key": "id", "amount": "line", "quantity": "qty", "unit_price": "rate"})), invoice)
    assert results["totals"].status == "mismatch"


@pytest.mark.parametrize(("op", "a", "b", "total", "status"), [
    ("add", "1,2 V", "200 mV", "1.4 V", "match"),
    ("subtract", "1,2 V", "200 mV", "1 V", "match"),
    ("multiply", "3 A", "2", "6 A", "match"),
    ("divide", "3 V", "500 mV", "6", "match"),
    ("divide", "1", "3", "0.333", "unknown"),
    ("divide", "1", "0", "0", "unknown"),
    ("add", "1 V", "1 A", "2 V", "unknown"),
    ("add", "1", "2", "4", "mismatch"),
])
def test_decimal_arithmetic(packet, op, a, b, total, status):
    slot, _, run, _ = packet
    compiled = program(spec("calc", "arithmetic", ["src.a", "src.b", "dst.total"], {"operation": op}))
    verdicts, _ = run(compiled, slot("src", (("a", a, "decimal"), ("b", b, "decimal"))),
                      slot("dst", (("total", total, "decimal"),)))
    assert verdicts["calc"].status == status


def test_hr_chronology_changes_and_incomplete_evidence(packet):
    slot, _, run, _ = packet
    agreement = slot("agreement", (("start", "2026-07-01", "date"), ("name", None, "text")))
    amendment = slot("amendment", (("revised", "2026-07-10", "date"), ("record", "HR-19", "identifier")))
    order = slot("order", (("effective", "2026-07-09", "date"), ("record", "HR-20", "identifier")))
    compiled = program(
        spec("chronology", "compare_fields", ["agreement.start", "order.effective"], {"operation": "before"}),
        spec("change", "compare_fields", ["amendment.revised", "order.effective"]),
        spec("record", "link", ["order.record", "amendment.record"]),
        spec("required", "require_field", ["agreement.name"]),
        spec("conditional", "require_field", ["agreement.name"], depends_on=["record"],
             when={"op": "status", "rule": "record", "is_status": "match"}),
    )
    results, _ = run(compiled, agreement, amendment, order)
    assert {key: item.status for key, item in results.items()} == dict(
        chronology="match", change="mismatch", record="mismatch", required="unknown", conditional="not_applicable",
    )


def test_document_pins_duplicates_and_scope(packet):
    slot, bundle, run, _ = packet
    document = slot("a", (("total", "2 V", "decimal"),))
    compiled = program(spec("present", "require_document", ["a.__document"]))
    changed = document.document.model_copy(update={"original": b"tampered"})
    assert run(compiled, document.model_copy(update={"document": changed}))[1].unavailable["a.__document"] == "snapshot_mismatch"
    wrong_version = document.document.pin.model_copy(update={"version_id": uuid4()})
    assert run(compiled, document.model_copy(update={"document": document.document.model_copy(update={"pin": wrong_version})})
               )[0]["present"].status == "unknown"
    assert run(compiled, document, document.model_copy(update={"alias": "b"}))[1].unavailable["a.__document"] == "ambiguous_document"
    foreign = document.expected.model_copy(update={"organization_id": uuid4()})
    with pytest.raises(ValidationError, match="cross organizations"):
        bundle(document.model_copy(update={"expected": foreign}))


def test_engineering_reference_uses_protected_snapshot_and_refuses_revocation(packet, monkeypatch):
    slot, bundle, run, settings = packet
    measured = slot("measured", (("voltage", "24400 mV", "decimal"),))
    approved = slot("spec", (("nominal", "24 V", "decimal"), ("margin", "500 mV", "decimal")), reference=True)
    documents = bundle(measured, approved)
    profile, pin = uuid4(), approved.expected
    compiled = program(spec("design", "tolerance", ["measured.voltage", "spec.nominal", "spec.margin"]),
                       profile=str(profile))
    assert run(compiled, measured, approved)[0]["design"].status == "unknown"
    version = EligibleVersion(pin.version_id, 1, pin.document_id, pin.project_id, "contract", "engineering",
                              pin.revision, pin.source_hash, datetime(2026, 1, 1, tzinfo=timezone.utc), None)
    requirement = Requirement(uuid4(), "voltage", "nominal", "numeric", frozenset({pin.version_id}))
    manifest = Manifest(1, (requirement,), profile, ProfileInfo(
        organization_id=pin.organization_id, industry="engineering", name="fixture",
    ))
    identity = Identity("reader", may_read_references=True, organization_id=pin.organization_id)
    criteria = RetrievalCriteria(pin.project_id, "contract", "engineering")
    monkeypatch.setattr(admission, "_snapshot", lambda *_: ((version,), manifest))
    authorized = admission.evaluate_authorized_set(None, identity, criteria, compiled, documents, settings)
    assert authorized.evaluation.results[0].decision.status == "match"
    assert authorized.evidence["spec.nominal"].pin.version_id == pin.version_id
    local_only = program(spec("local", "require_field", ["measured.voltage"]), profile=str(profile))
    incomplete = admission.evaluate_authorized_set(None, identity, criteria, local_only, bundle(measured), settings)
    assert incomplete.evaluation.results[0].decision.reason == "missing_required_reference"
    disguised = bundle(measured, approved.model_copy(update={"purpose": "subject"}))
    with pytest.raises(DocumentError) as denied:
        admission.evaluate_authorized_set(None, identity, criteria, compiled, disguised, settings)
    assert denied.value.status_code == 403
    snapshots = iter([((version,), manifest), ((), manifest)])
    monkeypatch.setattr(admission, "_snapshot", lambda *_: next(snapshots))
    with pytest.raises(DocumentError) as changed:
        admission.evaluate_authorized_set(None, identity, criteria, compiled, documents, settings)
    assert changed.value.status_code == 409


def test_scalar_registry_remains_available_but_structured_inputs_require_adapter():
    compiled = program(spec("need", "require_document", ["annex.__document"]))
    result = evaluate_program(compiled, {"annex.__document": {"data_type": "text", "value": "present"}})
    assert result.results[0].decision.reason == "incompatible_input_type"


@pytest.mark.parametrize("parameters", [
    {"key": "id", "columns": ["id"]},
    {"key": "id", "columns": ["qty"], "python": "return True"},
])
def test_table_dsl_rejects_ambiguous_columns_and_code(parameters):
    with pytest.raises(ValueError):
        program(spec("rows", "table_compare", ["one.__table.rows", "two.__table.rows"], parameters))


def test_table_budget_is_checked_before_comparison(packet, monkeypatch):
    slot, _, run, _ = packet
    document = slot("invoice", (("total", "6", "decimal"),),
                    rows=[("A-1", "1", "3", "3"), ("A-2", "1", "3", "3")])
    monkeypatch.setattr(sources_adapter, "MAX_ROWS", 1)
    with pytest.raises(ValueError, match="row limit"):
        run(program(spec("total", "table_total", ["invoice.__table.items", "invoice.total"],
                         {"key": "id", "amount": "line"})), document)
