from dataclasses import replace
from datetime import datetime, timezone
from io import BytesIO
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from docx import Document
from sqlalchemy.exc import OperationalError

from backend.comparison import service
from backend.comparison.catalog import Manifest, Requirement
from backend.comparison.matching import Binding
from backend.comparison.normalization import normalize_value
from backend.comparison.rules import evaluate
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.extraction.grounding import ground, normalize
from backend.extraction.schemas import Candidate, ExtractionResult
from backend.extraction.sources import load_sources
from backend.references.models import DocumentVersion
from backend.references.service import Identity
from backend.references.storage import LocalOriginalStorage, sha256
from backend.retrieval.chunks import build_chunks
from backend.retrieval.policy import EligibleVersion, RetrievalCriteria, VersionRevision
from backend.retrieval.search import SearchHit, SearchResult


def docx(*paragraphs, cells=None, merged=False):
    document = Document()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    if cells:
        table = document.add_table(rows=1, cols=2)
        for cell, value in zip(table.rows[0].cells, cells, strict=True):
            cell.text = value
        if merged:
            table.cell(0, 0).merge(table.cell(0, 1))
    output = BytesIO()
    document.save(output)
    return output.getvalue()


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    settings = Settings(_env_file=None)
    storage = LocalOriginalStorage(tmp_path)
    criteria = RetrievalCriteria(uuid4(), "contract", "controller")
    models, eligibility, hits = {}, [], []
    session = Mock()
    session.get.side_effect = lambda _, version_id: models[version_id]

    class SessionContext:
        def __enter__(self):
            return session

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(service, "registry_sessions", lambda _: SessionContext)
    admitted = Mock(side_effect=lambda *_: tuple(eligibility))
    monkeypatch.setattr(service, "list_eligible_versions", admitted)
    monkeypatch.setattr(service, "has_project_grant", Mock(return_value=True))
    retrieval = Mock(side_effect=lambda *_, **__: SearchResult("test-generation", "hybrid_rrf", tuple(hits)))
    monkeypatch.setattr(service, "search_references", retrieval)
    manifest = Mock(return_value=None)
    monkeypatch.setattr(service, "load_manifest", manifest)

    class Scenario:
        def __init__(self):
            self.options = dict(primary=MagicMock(), storage=storage, settings=settings, qdrant=Mock(), embedder=Mock(),
                                identity=Identity("reviewer", may_read_references=True), criteria=criteria)
            self.admission = admitted
            self.retrieval = retrieval
            self.eligible = eligibility
            self.hits = hits
            self.manifest = manifest

        def require(self, name, *refs, label=None, kind="numeric"):
            requirement = Requirement(uuid4(), name, label or name, kind, frozenset(ref.version_id for ref in refs))
            self.manifest.return_value = Manifest(1, (requirement,))
            return requirement

        def reference(self, *paragraphs, cells=None, merged=False, retrieved=True, revision="r2", document_id=None):
            data = docx(*paragraphs, cells=cells, merged=merged)
            digest = sha256(data)
            record = DocumentVersion(id=uuid4(), document_id=document_id or uuid4(), version_number=revision,
                                     status="approved", sha256=digest, size_bytes=len(data),
                                     storage_key=storage.put(data, digest))
            models[record.id] = record
            version = EligibleVersion(record.id, 4, record.document_id, criteria.project_id, criteria.authority,
                                      criteria.scope, revision, digest, datetime(2026, 1, 1, tzinfo=timezone.utc), None)
            eligibility.append(version)
            if retrieved:
                hits.extend(SearchHit(chunk, revision, version.policy_revision, 1.0)
                            for chunk in build_chunks(record, storage, settings))
            return version

        def input(self, name, value, *, cells=False, merged=False):
            data = docx(cells=(name, value), merged=merged) if cells else docx(f"{name}: {value}")
            sources = {source.id: source for source in load_sources(data, settings, "ooxml")[0]}
            if cells:
                source = next(s for s in sources.values() if s.kind == "cell" and (merged or s.column == 1))
                quote = value
            else:
                source = next(s for s in sources.values() if s.kind == "paragraph")
                quote = source.text
            normalized, unit, limit = normalize(value) or ({"kind": "text", "value": value}, None, "unspecified")
            field = ground(Candidate(name=name, raw_value=value, quote=quote, source_id=source.id,
                                     normalized_value=normalized, unit=unit, limit=limit), sources)
            extraction = ExtractionResult(document_sha256=sha256(data), parser="ooxml", provider="test",
                                          extractor_version="test", prompt_version="b1-technical-v3",
                                          status="completed", fields=[field])
            return data, extraction

        def compare(self, name, value, *refs, label=None, kind="numeric", cells=False, merged=False):
            data, extraction = self.input(name, value, cells=cells, merged=merged)
            self.require(name, *refs, label=label, kind=kind)
            binding = Binding(name, label or name, frozenset(ref.document_id for ref in refs), kind)
            result, = service.compare_document(data, extraction, (binding,), **self.options)
            return result

    return Scenario()


@pytest.mark.parametrize(("actual", "required", "status"), [
    ("24000 мВ", "24 V", "match"),
    ("23,99 В", "24 V", "mismatch"),
    ("1,5 кВ", "не менее 1500 V", "match"),
    ("0,5 кВ", ">= 600 V", "mismatch"),
    ("2000 мА", "не более 2 A", "match"),
    ("2000,01 мА", "< 2 A", "mismatch"),
    ("2 A", "< 2 A", "mismatch"),
    ("2 A", "> 2 A", "mismatch"),
    ("-15 °С", "−20…−10 °C", "match"),
    ("10–12 кГц", "9000–12000 Hz", "match"),
    ("5–10 V", "8–12 V", "unknown"),
    ("2–3 V", "4–5 V", "mismatch"),
    ("не менее 20 V", "24 V", "unknown"),
    ("24,05 В", "24 V ± 50 mV", "match"),
    ("23,949 V", "24 ± 0,05 В", "mismatch"),
    ("24 V", "24 V ± 0 V", "match"),
    ("2000 mW", "2 W", "match"),
    ("2 V", "2 A", "unknown"),
    ("2", "2 V", "unknown"),
    ("0,123456789012 MW", "123456,789012 W", "match"),
])
def test_numeric_rules(actual, required, status):
    assert evaluate(normalize_value(actual, "numeric"), normalize_value(required, "numeric"))[0] == status


@pytest.mark.parametrize("unsupported", ["до 10 V", "± 2 V", "10 V ± 2%", "10 V ± -1 V", "10 bar", "10–5 V", "—"])
def test_unsupported_numeric_grammar(unsupported):
    assert normalize_value(unsupported, "numeric") is None


def test_irrelevant_first_retrieval_result_cannot_decide(scenario):
    scenario.reference("Ток: 2 A")
    reference = scenario.reference("Напряжение: не более 24 V")
    result = scenario.compare("Напряжение", "25 В", reference)
    assert result.status == "mismatch"
    assert result.rule == "maximum"
    assert result.references[0].version == reference and reference.revision == "r2"
    assert result.claim.citation.text == "Напряжение: 25 В"
    assert result.references[0].claim.citation.text == "Напряжение: не более 24 V"
    for claim in (result.claim, result.references[0].claim):
        assert claim.citation.anchor.source_id.startswith("word/document.xml:")
        assert claim.citation.anchor.end - claim.citation.anchor.start == len(claim.citation.text)
    assert scenario.retrieval.call_args.kwargs["mode"] == "hybrid_rrf"


def test_match_with_explicit_tolerance_from_original(scenario):
    reference = scenario.reference("Напряжение: 24 V +/- 1 V")
    result = scenario.compare("Напряжение", "24.5 ± 0.1 V", reference)
    assert result.status == "match" and result.rule == "absolute_tolerance"
    assert result.normalized.interval.unit == "V"


def test_not_applicable_requires_explicit_approved_claim(scenario):
    reference = scenario.reference("Напряжение: не применимо")
    result = scenario.compare("Напряжение", "—", reference)
    assert result.status == "not_applicable" and result.rule == "explicit_not_applicable"
    assert result.references[0].claim.raw_value == "не применимо"


def test_conflicting_reference_outside_top_k(scenario):
    one = scenario.reference("Напряжение: не более 20 V")
    two = scenario.reference("Напряжение: не менее 25 V", retrieved=False)
    result = scenario.compare("Напряжение", "24 V", one, two)
    assert result.status == "unknown" and result.reason == "conflicting_references"
    assert {e.version for e in result.references} == {one, two}


@pytest.mark.parametrize("missing", ["no_eligible", "no_hybrid_hit", "missing_document", "no_requirement", "missing_input"])
def test_incomplete_corpus_cannot_produce_mismatch(scenario, missing):
    first = scenario.reference("Напряжение: 12 V", retrieved=missing != "no_hybrid_hit")
    references = (first,)
    if missing == "no_eligible":
        scenario.eligible.clear()
        scenario.hits.clear()
    if missing in {"missing_document", "no_requirement"}:
        second = scenario.reference("Ток: 2 A", retrieved=False)
        references += (second,)
        if missing == "missing_document":
            scenario.eligible.remove(second)
    result = scenario.compare("Напряжение", "—" if missing == "missing_input" else "24 V", *references)
    assert result.status == "unknown"


def test_similar_artifacts_are_compared_only_with_exact_binding(scenario):
    wrong_slot = scenario.reference("Артикул A-010/20: M12-44")
    assert scenario.compare("Артикул A-010/2", "M12-45", wrong_slot, kind="identifier").status == "unknown"
    case_sensitive_slot = scenario.reference("Артикул a-010/2: M12-44")
    assert scenario.compare("Артикул A-010/2", "M12-45", case_sensitive_slot, kind="identifier").status == "unknown"
    selected_slot = scenario.reference("Артикул разъёма: A-010/20")
    result = scenario.compare("Артикул разъёма", "A-010/2", selected_slot, kind="identifier")
    assert result.status == "mismatch" and result.reason == "different_identifier"
    assert scenario.compare("Артикул разъёма", "A-010/20", selected_slot, kind="identifier").status == "match"


def test_identifier_binding_never_treats_prose_or_a_bound_as_an_article(scenario):
    reference = scenario.reference("Артикул: не менее 20")
    assert scenario.compare("Артикул", "A-010/2", reference, kind="identifier").status == "unknown"
    assert normalize_value("ГОСТ Р 14254-2015", "identifier").identifier == "ГОСТ Р 14254-2015"


def test_archived_version_is_not_used_even_if_retrieved(scenario):
    old = scenario.reference("Напряжение: 12 V", revision="r1")
    scenario.eligible.remove(old)
    new = scenario.reference("Напряжение: 24 V", document_id=old.document_id)
    result = scenario.compare("Напряжение", "24 V", new)
    assert result.status == "match" and [item.version for item in result.references] == [new]


@pytest.mark.parametrize("change", ["archive", "acl_revision"])
def test_change_between_retrieval_and_comparison_aborts(scenario, change):
    reference = scenario.reference("Напряжение: 12 V")
    current = () if change == "archive" else (replace(reference, policy_revision=5),)
    scenario.admission.side_effect = [(reference,), current]
    with pytest.raises(DocumentError) as error:
        scenario.compare("Напряжение", "24 V", reference)
    assert error.value.code == "comparison_reference_snapshot_changed"


def test_saved_reference_is_rechecked_before_use(scenario, monkeypatch):
    reference = scenario.reference("Напряжение: 24 V")
    result = scenario.compare("Напряжение", "24 V", reference)
    check = Mock(side_effect=[(reference,), (replace(reference, source_hash="0" * 64),)])
    monkeypatch.setattr(service, "check_eligible_versions", check)
    options = scenario.options
    arguments = options["primary"], options["identity"], options["criteria"], result.references
    service.revalidate_references(*arguments)
    assert check.call_args.args[-1] == {VersionRevision(reference.version_id, reference.policy_revision)}
    with pytest.raises(DocumentError, match="Допуск"):
        service.revalidate_references(*arguments)


@pytest.mark.parametrize("reason", ["acl", "archive"])
def test_saved_reference_cannot_be_reused_after_revocation(scenario, monkeypatch, reason):
    reference = scenario.reference("Напряжение: 24 V")
    result = scenario.compare("Напряжение", "24 V", reference)
    remaining = () if reason == "archive" else (replace(reference, policy_revision=5),)
    monkeypatch.setattr(service, "check_eligible_versions", Mock(return_value=remaining))
    options = scenario.options
    with pytest.raises(DocumentError) as revoked:
        service.revalidate_references(options["primary"], options["identity"], options["criteria"], result.references)
    assert revoked.value.status_code == 409


def test_explicit_exclusion_conflicting_with_requirement_is_unknown(scenario):
    one = scenario.reference("Напряжение: not applicable")
    two = scenario.reference("Напряжение: 24 V", retrieved=False)
    result = scenario.compare("Напряжение", "24 V", one, two)
    assert result.status == "unknown" and result.reason == "conflicting_references"


def test_ambiguous_second_claim_in_same_reference_blocks_mismatch(scenario):
    reference = scenario.reference("Напряжение: 12 V", cells=("Напряжение", "24 V"), merged=True)
    result = scenario.compare("Напряжение", "24 V", reference)
    assert result.status == "unknown" and result.reason == "incomplete_or_ambiguous_reference"


def test_merged_tables_are_not_inferred(scenario):
    good = scenario.reference(cells=("Напряжение", "24 V"))
    assert scenario.compare("Напряжение", "24 В", good, cells=True).status == "match"
    assert scenario.compare("Напряжение", "24 В", good, cells=True, merged=True).status == "unknown"
    merged = scenario.reference(cells=("Напряжение", "12 V"), merged=True)
    result = scenario.compare("Напряжение", "24 V", merged)
    assert result.status == "unknown"


def test_authentication_and_database_errors_propagate(scenario):
    reference = scenario.reference("Напряжение: 24 V")
    identity = scenario.options["identity"]
    scenario.options["identity"] = None
    with pytest.raises(DocumentError) as auth:
        scenario.compare("Напряжение", "24 V", reference)
    assert auth.value.status_code == 401
    scenario.admission.assert_not_called()
    scenario.options["identity"] = identity
    scenario.admission.side_effect = OperationalError(None, None, OSError("down"))
    with pytest.raises(OperationalError):
        scenario.compare("Напряжение", "24 V", reference)


def test_project_denial_aborts_even_without_retrieval_candidates(scenario, monkeypatch):
    reference = scenario.reference("Напряжение: 24 V")
    scenario.eligible.clear()
    monkeypatch.setattr(service, "has_project_grant", Mock(return_value=False))
    with pytest.raises(DocumentError) as auth:
        scenario.compare("Напряжение", "24 V", reference)
    assert auth.value.status_code == 403
    scenario.retrieval.assert_not_called()


def test_input_hash_and_anchor_must_match(scenario):
    reference = scenario.reference("Напряжение: 24 V")
    data, extraction = scenario.input("Напряжение", "12 V")
    scenario.require("Напряжение", reference)
    binding = Binding("Напряжение", "Напряжение", frozenset({reference.document_id}), "numeric")
    with pytest.raises(DocumentError) as invalid:
        service.compare_document(docx("Напряжение: 24 V"), extraction, (binding,), **scenario.options)
    assert invalid.value.code == "comparison_input_hash_mismatch"
    extraction.fields[0].quote_end -= 1
    result, = service.compare_document(data, extraction, (binding,), **scenario.options)
    assert result.status == "unknown" and result.claim is None
    assert result.reason == "extraction_incomplete"


def test_missing_b1_candidate_is_recovered_with_original_anchor(scenario):
    name = "Максимальный ток"
    reference = scenario.reference(f"{name}: не более 2 A")
    requirement = scenario.require(name, reference)
    data, extraction = scenario.input(name, "2,5 A")
    extraction.fields = []
    result, = service.compare_document(data, extraction, (), **scenario.options)
    assert (result.status, result.requirement_id, result.extraction_incomplete) == ("mismatch", requirement.id, True)
    assert result.claim.citation.text == f"{name}: 2,5 A"


def test_missing_required_parameter_has_a_result(scenario):
    reference = scenario.reference("Напряжение: 24 V")
    requirement = scenario.require("Напряжение", reference)
    data, extraction = scenario.input("Ток", "2 A")
    result, = service.compare_document(data, extraction, (), **scenario.options)
    assert (result.status, result.reason) == ("unknown", "missing_required_parameter")
    assert result.requirement_id == requirement.id and result.raw_value is None
    assert result.claim is None and result.references[0].version == reference


def test_explicit_blank_value_is_classified_as_missing(scenario):
    reference = scenario.reference("Напряжение: 24 V")
    result = scenario.compare("Напряжение", "—", reference)
    assert (result.status, result.reason) == ("unknown", "missing_required_parameter")
    assert result.claim.citation.text == "Напряжение: —"


def test_legacy_binding_does_not_prove_full_coverage(scenario):
    ref = scenario.reference("Напряжение: 24 V")
    annex = scenario.reference("Напряжение: 24 V")
    scenario.require("Напряжение", ref, annex)
    data, extraction = scenario.input("Напряжение", "24 V")
    incomplete = Binding("Напряжение", "Напряжение", frozenset({ref.document_id}), "numeric")
    result, = service.compare_document(data, extraction, (incomplete,), **scenario.options)
    assert (result.status, result.reason) == ("unknown", "incomplete_reference_binding")


def test_manifest_unavailable_even_with_matching_retrieval_and_binding(scenario):
    ref = scenario.reference("Напряжение: 24 V")
    data, extraction = scenario.input("Напряжение", "24 V")
    hint = Binding("Напряжение", "Напряжение", frozenset({ref.document_id}), "numeric")
    result, = service.compare_document(data, extraction, (hint,), **scenario.options)
    assert (result.status, result.reason) == ("unknown", "authoritative_requirements_unavailable")
    scenario.retrieval.assert_not_called()


def test_manifest_revision_is_rechecked_before_verdict(scenario):
    ref = scenario.reference("Напряжение: 24 V")
    requirement = scenario.require("Напряжение", ref)
    scenario.manifest.side_effect = [Manifest(1, (requirement,)), Manifest(2, (requirement,))]
    data, extraction = scenario.input("Напряжение", "24 V")
    with pytest.raises(DocumentError) as changed:
        service.compare_document(data, extraction, (), **scenario.options)
    assert changed.value.status_code == 409


def test_database_catalog_error_is_not_unknown(scenario):
    data, extraction = scenario.input("Напряжение", "24 V")
    scenario.manifest.side_effect = OperationalError(None, None, OSError("down"))
    with pytest.raises(OperationalError):
        service.compare_document(data, extraction, (), **scenario.options)


@pytest.mark.parametrize(("second", "expected"), [("24000 мВ", "match"), ("12 V", "unknown")])
def test_same_name_claims_aggregate_once_per_requirement(scenario, second, expected):
    ref = scenario.reference("Напряжение: 24 V")
    scenario.require("Напряжение", ref)
    data, extraction = scenario.input("Напряжение", "24 V")
    data = docx("Напряжение: 24 V", f"Напряжение: {second}")
    extraction.fields = []
    extraction.document_sha256 = sha256(data)
    result, = service.compare_document(data, extraction, (), **scenario.options)
    assert result.status == expected and result.extraction_incomplete
    assert [claim.raw_value for claim in result.input_evidence] == ["24 V", second]


def test_distinct_requirements_with_same_name_each_have_one_result(scenario):
    exact = scenario.reference("Напряжение: 24 V")
    maximum = scenario.reference("Напряжение: не более 20 V")
    first = scenario.require("Напряжение", exact)
    second = scenario.require("Напряжение", maximum)
    scenario.manifest.return_value = Manifest(1, (first, second))
    data, extraction = scenario.input("Напряжение", "24 V")
    results = service.compare_document(data, extraction, (), **scenario.options)
    assert [(result.requirement_id, result.status) for result in results] == [
        (first.id, "match"), (second.id, "mismatch"),
    ]


def test_missing_appendix_blocks_all_matches_but_preserves_other_violation(scenario):
    correct = scenario.reference("Напряжение: 24 V")
    maximum = scenario.reference("Напряжение: не более 20 V")
    appendix = scenario.reference("Напряжение: 24 V", retrieved=False)
    first = scenario.require("Напряжение", correct)
    second = scenario.require("Напряжение", maximum)
    third = scenario.require("Напряжение", correct, appendix)
    scenario.eligible.remove(appendix)
    scenario.manifest.return_value = Manifest(1, (first, second, third), uuid4())
    data, extraction = scenario.input("Напряжение", "24 V")
    report = service.compare_document(data, extraction, (), **scenario.options)
    assert (report.status, report.complete) == ("unknown", False)
    assert [(result.status, result.reason) for result in report.results] == [
        ("unknown", "comparison_incomplete"),
        ("mismatch", "outside_allowed_values"),
        ("unknown", "incomplete_or_ambiguous_reference"),
    ]


def test_saved_comparison_requires_current_manifest_and_access_even_without_reference_citations(scenario):
    ref = scenario.reference("Напряжение: 24 V")
    requirement = scenario.require("Напряжение", ref)
    manifest = Manifest(1, (requirement,), uuid4())
    scenario.manifest.return_value = manifest
    data, extraction = scenario.input("Напряжение", "24 V")
    report = service.compare_document(data, extraction, (), **scenario.options)
    assert (report.status, report.complete) == ("match", True)
    primary, identity = (scenario.options[key] for key in ("primary", "identity"))
    service.revalidate_comparison(primary, identity, report)
    for next_manifest in (replace(manifest, revision=2), replace(manifest, id=uuid4()), None):
        scenario.manifest.return_value = next_manifest
        with pytest.raises(DocumentError) as changed:
            service.revalidate_comparison(primary, identity, report)
        assert changed.value.status_code == 409
    scenario.manifest.return_value = manifest
    scenario.eligible[:] = [replace(ref, policy_revision=5)]
    with pytest.raises(DocumentError) as changed:
        service.revalidate_comparison(primary, identity, replace(report, results=()))
    assert changed.value.status_code == 409
