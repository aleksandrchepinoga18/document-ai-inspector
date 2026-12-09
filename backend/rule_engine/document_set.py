"""Prepare bounded, source-verified inputs for the existing rule engine."""

from collections import Counter, defaultdict
from decimal import Context, localcontext
from typing import Annotated, Literal
from uuid import UUID

from docx.oxml.ns import qn
from pydantic import Field, model_validator

from backend.comparison.evidence import document_claims
from backend.comparison.matching import label_key, matching_claims
from backend.comparison.normalization import Value
from backend.comparison.profiles import Rule
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.documents.parser import parse_document
from backend.documents.security import validate_docx
from backend.extraction.grounding import SCALAR
from backend.extraction.sources import original_sources
from backend.references.storage import sha256
from backend.retrieval.chunks import Anchor, SourceText, _column_headers
from backend.rule_engine.contracts import MAX_FACTS, Contract, Evaluation, Fact
from backend.rule_engine.engine import CompiledProgram, _evaluate
from backend.rule_engine.validators import fact_text


MAX_DOCUMENTS = 16
MAX_DOCUMENT_BYTES = 16 * 1024 * 1024
MAX_FIELDS_PER_DOCUMENT = 32
MAX_ROWS = 128
MAX_CELLS = 512
Alias = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,23}$", max_length=24)]
Label = Annotated[str, Field(min_length=1, max_length=250)]
DataType = Literal["decimal", "identifier", "text", "boolean", "date"]

_NORMALIZERS = {kind: Rule(data_type=kind, operation="exact", expected=sample) for kind, sample in (
    ("decimal", "0"), ("identifier", "A1"), ("text", "text"), ("boolean", True), ("date", "2000-01-01"),
)}


class DocumentPin(Contract):
    document_id: UUID
    version_id: UUID
    revision: Annotated[str, Field(min_length=1, max_length=80)]
    source_hash: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$", max_length=64)]
    organization_id: UUID
    project_id: UUID


class DocumentInput(Contract):
    pin: DocumentPin
    original: Annotated[bytes, Field(min_length=1, max_length=MAX_DOCUMENT_BYTES)]


class FieldSelection(Contract):
    name: Alias
    label: Label
    data_type: DataType


class TableSelection(Contract):
    name: Alias
    source_id: Annotated[str, Field(min_length=1, max_length=512)]
    columns: Annotated[tuple[FieldSelection, ...], Field(min_length=1, max_length=8)]

    @model_validator(mode="after")
    def unique_columns(self):
        if (len({item.name for item in self.columns}) != len(self.columns)
                or len({item.label for item in self.columns}) != len(self.columns)):
            raise ValueError("Duplicate table column selection.")
        return self


class DocumentSlot(Contract):
    alias: Alias
    document_type: Label
    role: Label
    purpose: Literal["subject", "reference"]
    expected: DocumentPin
    document: DocumentInput | None = None
    fields: Annotated[tuple[FieldSelection, ...], Field(max_length=MAX_FIELDS_PER_DOCUMENT)] = ()
    tables: Annotated[tuple[TableSelection, ...], Field(max_length=8)] = ()

    @model_validator(mode="after")
    def unique_selectors(self):
        for selectors in (self.fields, self.tables):
            if len({item.name for item in selectors}) != len(selectors):
                raise ValueError("Duplicate document selector.")
        return self


class DocumentSet(Contract):
    """Trusted configuration, pinned to one organization and project."""

    organization_id: UUID
    project_id: UUID
    slots: Annotated[tuple[DocumentSlot, ...], Field(min_length=1, max_length=MAX_DOCUMENTS)]

    @model_validator(mode="after")
    def check_scope_and_budget(self):
        scope = self.organization_id, self.project_id
        if len({slot.alias for slot in self.slots}) != len(self.slots):
            raise ValueError("Duplicate document alias.")
        for slot in self.slots:
            for pin in (slot.expected, slot.document.pin if slot.document else slot.expected):
                if (pin.organization_id, pin.project_id) != scope:
                    raise ValueError("The document set cannot cross organizations or projects.")
        if sum(len(slot.document.original) for slot in self.slots if slot.document) > MAX_DOCUMENT_BYTES:
            raise ValueError("Document set byte limit exceeded.")
        if sum(1 + len(slot.fields) + len(slot.tables) for slot in self.slots) > MAX_FACTS:
            raise ValueError("Document selector limit exceeded.")
        return self


class PresentDocument(Contract):
    pin: DocumentPin
    document_type: Label
    role: Label
    purpose: Literal["subject", "reference"]
    parser: Literal["ooxml"] = "ooxml"


class ObservedScalar(Fact):
    pin: DocumentPin
    normalized: Value
    citations: tuple[SourceText, ...]


class ObservedConstraint(Contract):
    pin: DocumentPin
    raw_value: str
    normalized: Value
    citations: tuple[SourceText, ...]


class TableRow(Contract):
    cells: dict[str, ObservedScalar | None]


class ObservedTable(Contract):
    pin: DocumentPin
    source_id: str
    headers: dict[str, SourceText]
    rows: tuple[TableRow, ...]


class DocumentEvaluation(Contract):
    evaluation: Evaluation
    rule_inputs: dict[str, tuple[str, ...]]
    expected_documents: dict[str, DocumentPin]
    evidence: dict[str, PresentDocument | ObservedScalar | ObservedTable]
    unavailable: dict[str, str]


def _scalar(raw: str, kind: DataType, pin: DocumentPin, citations: tuple[SourceText, ...]) -> ObservedScalar | None:
    if not raw or len(raw) > 250:
        return None
    unit = None
    value = raw
    if kind == "decimal":
        number = SCALAR.fullmatch(raw)
        if number is None or number["bound"]:
            return None
        value, unit = number["number"], number["unit"]
        if unit is not None and len(unit) > 12:
            return None
    elif kind == "boolean":
        value = {"true": True, "false": False, "да": True, "нет": False}.get(raw.casefold())
        if value is None:
            return None
    fact = Fact(data_type=kind, value=value, unit=unit)
    rendered, _ = fact_text(fact)
    with localcontext(Context(prec=60)):
        normalized = _NORMALIZERS[kind].parse(rendered) if rendered is not None else None
    if normalized is None:
        return None
    return ObservedScalar(data_type=kind, value=value, unit=unit, pin=pin, normalized=normalized, citations=citations)


def _literal(source) -> SourceText:
    text = source.text or ""
    value = text.strip()
    start = len(text) - len(text.lstrip())
    return SourceText(Anchor(source.id, start, start + len(value)), value)


def _safe_cell(cell, citable, cell_nodes) -> bool:
    node = cell_nodes.get((cell.row, cell.column))
    return (node is not None and len(node.findall(qn("w:p"))) == 1
            and all(child.tag in {qn("w:p"), qn("w:tcPr")} for child in node)
            and (cell.citable or (cell.table_id, cell.row, cell.column, cell.text) in citable))


def _table(parsed, by_table, citable, selection, pin, budget) -> ObservedTable | None:
    node = parsed.node_map.get(selection.source_id)
    if node is None or node.tag != qn("w:tbl") or node.getparent().tag != qn("w:body"):
        return None
    rows = node.findall(qn("w:tr"))
    if max(0, len(rows) - 1) > MAX_ROWS:
        raise ValueError("Document table row limit exceeded.")
    header_rows = {i for i, row in enumerate(rows)
                   if row.xpath("./w:trPr/w:tblHeader[not(@w:val='0' or @w:val='false' or @w:val='off')]")}
    cells = by_table.get(selection.source_id, {})
    headers = _column_headers(node, rows, header_rows, cells, 160)
    if not headers or len(rows) < 2:
        return None
    cell_nodes = {(i, j): cell for i, row in enumerate(rows) for j, cell in enumerate(row.findall(qn("w:tc")))}
    requested = {}
    for column in selection.columns:
        matches = [cell for cell in cells[0] if cell.column in headers and (cell.text or "").strip() == column.label]
        if len(matches) != 1 or not _safe_cell(matches[0], citable, cell_nodes):
            return None
        requested[column.name] = (column, matches[0])
    budget[0] += len(rows) - 1
    budget[1] += (len(rows) - 1) * len(requested)
    if budget[0] > MAX_ROWS or budget[1] > MAX_CELLS:
        raise ValueError("Document set row or cell limit exceeded.")
    result = []
    for index in range(1, len(rows)):
        row = {}
        for name, (column, header) in requested.items():
            cell = cells[index][header.column]
            literal = _literal(cell)
            row[name] = (_scalar(literal.text, column.data_type, pin, (literal,))
                         if _safe_cell(cell, citable, cell_nodes) else None)
        result.append(TableRow(cells=row))
    return ObservedTable(pin=pin, source_id=selection.source_id,
                         headers={name: _literal(header) for name, (_, header) in requested.items()}, rows=tuple(result))


def _prepare_set(document_set: DocumentSet, settings: Settings, admitted: frozenset[DocumentPin],
                 *, catalog: bool = False):
    facts, unavailable = {}, {}
    documents = Counter(slot.expected.document_id for slot in document_set.slots)
    versions = Counter(slot.expected.version_id for slot in document_set.slots)
    budget = [0, 0]
    for slot in document_set.slots:
        key = f"{slot.alias}.__document"
        pin = slot.expected
        if documents[pin.document_id] != 1 or versions[pin.version_id] != 1:
            unavailable[key] = "ambiguous_document"
        elif slot.purpose == "reference" and pin not in admitted:
            unavailable[key] = "reference_not_admitted"
        elif slot.document is None:
            unavailable[key] = "missing_document"
        elif slot.document.pin != pin or sha256(slot.document.original) != pin.source_hash:
            unavailable[key] = "snapshot_mismatch"
        else:
            try:
                validate_docx(slot.document.original, settings)
                parsed = parse_document(slot.document.original)
                sources, notes = original_sources(parsed)
            except DocumentError:
                unavailable[key] = "invalid_original"
                continue
            facts[key] = PresentDocument(pin=pin, role=slot.role, document_type=slot.document_type, purpose=slot.purpose)
            source_map = {source.id: source for source in sources}
            empty_labels = set()
            grounded_claims = frozenset()
            if catalog:
                # An explicit empty declaration can make a field ambiguous across subjects.
                empty_labels = {
                    label_key(line[:-1])
                    for source in sources if source.kind in {"paragraph", "heading"} and source.text
                    for line in map(str.strip, source.text.splitlines()) if line.endswith((":", "="))
                }
                grounded_claims = frozenset(document_claims(source_map))
            for field in slot.fields:
                path = f"{slot.alias}.{field.name}"
                claims, blocked = matching_claims(source_map, field.label)
                blocked |= label_key(field.label) in empty_labels
                fact = None
                if (not blocked and len(claims) == 1
                        and (not catalog or (claims[0] in grounded_claims
                                             and label_key(claims[0].name) == label_key(field.label)))):
                    claim = claims[0]
                    citations = (claim.citation, claim.label) if claim.label else (claim.citation,)
                    if catalog and slot.purpose == "reference":
                        with localcontext(Context(prec=60)):
                            normalized = _NORMALIZERS[field.data_type].parse(claim.raw_value)
                        if normalized is not None and len(claim.raw_value) <= 250:
                            fact = ObservedConstraint(pin=pin, raw_value=claim.raw_value,
                                                      normalized=normalized, citations=citations)
                    else:
                        fact = _scalar(claim.raw_value, field.data_type, pin, citations)
                if fact is None:
                    unavailable[path] = ("field_absent" if catalog and not (blocked or claims or notes)
                                         else "missing_or_unverified_field")
                else:
                    facts[path] = fact
            by_table = defaultdict(lambda: defaultdict(list))
            citable = set()
            for source in sources:
                if source.kind == "cell":
                    by_table[source.table_id][source.row].append(source)
                if source.kind == "paragraph" and source.citable and source.table_id is not None:
                    citable.add((source.table_id, source.row, source.column, source.text))
            for table in slot.tables:
                path = f"{slot.alias}.__table.{table.name}"
                observed = _table(parsed, by_table, citable, table, pin, budget)
                if observed is None:
                    unavailable[path] = "unsupported_or_missing_table"
                else:
                    facts[path] = observed
    return facts, unavailable


def _evaluate_set(program: CompiledProgram, document_set: DocumentSet, settings: Settings,
                  admitted: frozenset[DocumentPin], mandatory_references: frozenset[UUID] = frozenset(),
                  ) -> DocumentEvaluation:
    facts, unavailable = _prepare_set(document_set, settings, admitted)
    inputs = {rule.definition.id: rule.definition.inputs for rule in program._rules}
    used = {key for rule_inputs in inputs.values() for key in rule_inputs}
    expected = {slot.alias: slot.expected for slot in document_set.slots
                if slot.purpose == "subject" or slot.expected in admitted}
    present_references = {fact.pin.version_id for fact in facts.values()
                          if isinstance(fact, PresentDocument) and fact.purpose == "reference"}
    blocked = "missing_required_reference" if not mandatory_references <= present_references else None
    return DocumentEvaluation(evaluation=_evaluate(program, facts, blocked), rule_inputs=inputs, expected_documents=expected,
                              evidence={key: item for key, item in facts.items() if key in used}, unavailable=unavailable)


def evaluate_document_set(program: CompiledProgram, document_set: DocumentSet, settings: Settings) -> DocumentEvaluation:
    """Evaluate local subjects. Reference facts require the authorized adapter."""
    return _evaluate_set(program, document_set, settings, frozenset())
