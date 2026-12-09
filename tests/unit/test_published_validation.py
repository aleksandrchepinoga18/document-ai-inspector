import json
from dataclasses import replace
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from docx import Document
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from backend.api.references import verified_identity
from backend.api.validation import router
from backend.comparison import validation
from backend.comparison.catalog import Manifest, Requirement
from backend.comparison.profiles import ProfileInfo, Rule
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.main import create_app
from backend.references.service import Identity
from backend.references.storage import sha256
from backend.retrieval.policy import EligibleVersion
from backend.rule_engine import ValidatorRegistry
from backend.rule_engine import document_set
from backend.rule_engine.validators import SCALAR_COMPARISON


def original(*paragraphs):
    document = Document()
    for text in paragraphs:
        document.add_paragraph(text)
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


@pytest.fixture
def packet(monkeypatch):
    organization, project, profile = uuid4(), uuid4(), uuid4()
    criteria = dict(project_id=project, authority="corp", scope="packet")
    actor = Identity("verified-reader", may_read_references=True, organization_id=organization)
    originals, metadata, admission = {}, {}, {}

    def add(*paragraphs, kind):
        body = original(*paragraphs)
        digest, version_id, document_id = sha256(body), uuid4(), uuid4()
        key = f"{digest}.docx"
        originals[key] = body
        metadata[version_id] = (version_id, document_id, "v1", digest, key, len(body), kind)
        admission[version_id] = EligibleVersion(
            version_id, 3, document_id=document_id, revision="v1", source_hash=digest,
            valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc), valid_until=None, **criteria,
        )
        return validation.SelectedDocument(document_id=document_id, version_id=version_id)

    primary = MagicMock()
    conn = primary.connect.return_value.execution_options.return_value.__enter__.return_value
    conn.execute.return_value.all.side_effect = lambda: [row for key, row in metadata.items() if key in admission]
    reference = add("Voltage limit: at most 24 V", "Safety class: A1", kind="specification")
    subject = add("Measured voltage: 24000 mV", kind="inspection")
    annex = add("Class: A1", kind="annex")
    rules = (
        Requirement(uuid4(), "Measured voltage", "Voltage limit", "numeric", frozenset({reference.version_id}),
                    Rule(data_type="decimal", operation="maximum", maximum="24", unit="V")),
        Requirement(uuid4(), "Class", "Safety class", "identifier", frozenset({reference.version_id}),
                    Rule(data_type="identifier", operation="exact", expected="A1")),
    )
    manifest = Mock(return_value=Manifest(3, rules, profile, ProfileInfo(
        organization_id=organization, industry="engineering", name="Packet",
    )))
    eligible = Mock(side_effect=lambda _, __, ___, *, version_ids: tuple(
        item for key, item in admission.items() if key in version_ids
    ))
    grant = Mock(return_value=True)
    monkeypatch.setattr(validation, "load_manifest", manifest)
    monkeypatch.setattr(validation, "list_eligible_versions", eligible)
    monkeypatch.setattr(validation, "has_project_grant", grant)
    storage = Mock()
    storage.read.side_effect = lambda key, *_: originals[key]
    settings = Settings(_env_file=None, reference_database_url="")
    service = validation.ValidationService(primary, storage, settings)
    request = validation.ValidationRequest(organization_id=organization, profile_id=profile,
                                           documents=(subject, annex), **criteria)
    return SimpleNamespace(service=service, actor=actor, request=request, manifest=manifest, primary=primary,
                           conn=conn, eligible=eligible, grant=grant, storage=storage, reference=reference,
                           subject=subject, annex=annex, metadata=metadata, admission=admission,
                           originals=originals, add=add, settings=settings)


def run(packet, request=None):
    return json.loads(packet.service.start(packet.actor, request or packet.request))


def test_published_packet_and_reproducibility(packet):
    report = run(packet)
    restored = packet.service.get(packet.actor, UUID(report["run_id"]))
    assert json.loads(restored) == report
    assert report["status"] == "match" and report["complete"]
    assert (report["profile_revision"], report["mapping_version"], report["dsl_schema_version"]) == (3, 1, 1)
    assert {item["purpose"] for item in report["documents"].values()} == {"subject", "reference"}
    voltage, identifier = report["results"]
    assert voltage["validator"] == "core.compare" and voltage["validator_version"] == 1
    subject, = voltage["subject_evidence"]
    assert subject["normalized"]["interval"]["low"] == "24"
    assert subject["citations"][0]["text"] == "Measured voltage: 24000 mV"
    assert subject["citations"][0]["anchor"]["source_id"]
    assert voltage["reference_evidence"][0]["raw_value"] == "at most 24 V"
    assert identifier["subject_evidence"][0]["pin"]["version_id"] == str(packet.annex.version_id)
    assert packet.manifest.call_count == packet.eligible.call_count == 4
    packet.primary.connect.return_value.execution_options.assert_called_with(isolation_level="REPEATABLE READ")
    repeated = run(packet, packet.request.model_copy(update={"documents": packet.request.documents[::-1]}))
    assert repeated.pop("run_id") != report.pop("run_id")
    assert repeated == report


@pytest.mark.parametrize(("change", "code"), [
    ("unpublished", "validation_profile_unavailable"),
    ("other_profile", "validation_profile_unavailable"),
    ("old_revision", "comparison_reference_snapshot_changed"),
    ("other_org", "validation_access_denied"),
    ("other_project", "validation_access_denied"),
    ("wrong_document", "validation_access_denied"),
    ("wrong_version", "validation_access_denied"),
    ("revoked_subject", "validation_access_denied"),
    ("reference_as_subject", "validation_document_role"),
    ("wrong_sql_hash", "comparison_reference_snapshot_changed"),
    ("wrong_sql_version", "comparison_reference_snapshot_changed"),
])
def test_denies_before_original_read(packet, change, code):
    data = packet.request
    version_id = packet.subject.version_id
    if change == "unpublished":
        packet.manifest.return_value = None
    elif change == "other_profile":
        data = data.model_copy(update={"profile_id": uuid4()})
    elif change == "old_revision":
        data = data.model_copy(update={"profile_revision": 2})
    elif change == "other_org":
        data = data.model_copy(update={"organization_id": uuid4()})
    elif change == "other_project":
        data = data.model_copy(update={"project_id": uuid4()})
        packet.manifest.return_value = None
        packet.grant.return_value = False
    elif change in {"wrong_document", "wrong_version"}:
        key = "document_id" if change == "wrong_document" else "version_id"
        data = data.model_copy(update={"documents": (packet.subject.model_copy(update={key: uuid4()}),)})
    elif change == "revoked_subject":
        del packet.admission[version_id]
    elif change == "reference_as_subject":
        data = data.model_copy(update={"documents": (packet.reference,)})
    else:
        row = list(packet.metadata[version_id])
        row[3 if change == "wrong_sql_hash" else 2] = "changed"
        packet.metadata[version_id] = tuple(row)
    with pytest.raises(DocumentError) as error:
        run(packet, data)
    assert error.value.code == code
    packet.storage.read.assert_not_called()


def test_original_is_hashed_independently_of_storage(packet):
    key = packet.metadata[packet.subject.version_id][4]
    source = packet.originals[key]
    packet.originals[key] = bytes([source[0] ^ 1]) + source[1:]
    with pytest.raises(DocumentError, match="Происхождение"):
        run(packet)


@pytest.mark.parametrize("stage", ["during_run", "saved_report"])
def test_original_change_blocks_delivery(packet, monkeypatch, stage):
    key = packet.metadata[packet.subject.version_id][4]
    original = packet.originals[key]

    def corrupt():
        packet.originals[key] = bytes([original[0] ^ 1]) + original[1:]

    if stage == "saved_report":
        saved = run(packet)
        corrupt()
        deliver = lambda: packet.service.get(packet.actor, UUID(saved["run_id"]))
    else:
        evaluate = validation.evaluate_program

        def finish(*args):
            result = evaluate(*args)
            corrupt()
            return result

        monkeypatch.setattr(validation, "evaluate_program", finish)
        deliver = lambda: run(packet)
    with pytest.raises(DocumentError) as failure:
        deliver()
    assert failure.value.code == "validation_original_invalid"


@pytest.mark.parametrize("event", ["reference_revoked", "subject_revoked", "published_revision", "policy_changed"])
def test_rechecks_after_evaluation_and_on_report_read(packet, monkeypatch, event):
    saved = run(packet)
    evaluator = validation.evaluate_program

    def evaluate_then_change(*args):
        result = evaluator(*args)
        if event == "published_revision":
            packet.manifest.return_value = replace(packet.manifest.return_value, revision=4)
        elif event == "policy_changed":
            version = packet.admission[packet.reference.version_id]
            packet.admission[version.version_id] = replace(version, policy_revision=4)
        else:
            packet.admission.pop(packet.reference.version_id if event == "reference_revoked" else packet.subject.version_id)
        return result

    monkeypatch.setattr(validation, "evaluate_program", evaluate_then_change)
    with pytest.raises(DocumentError) as error:
        run(packet)
    assert error.value.status_code == 409
    assert len(packet.service._runs) == 1
    with pytest.raises(DocumentError) as error:
        packet.service.get(packet.actor, UUID(saved["run_id"]))
    assert error.value.status_code == 409


@pytest.mark.parametrize(("lines", "status", "reason"), [
    (("Measured voltage: 30 V",), "mismatch", "outside_allowed_values"),
    (("Measured voltage: —",), "unknown", "unconfirmed_document_facts"),
    (("Unrelated text",), "unknown", "missing_subject_field"),
    (("Measured voltage: 24 V", "Measured voltage: 25 V"), "unknown", "unconfirmed_document_facts"),
])
def test_grounding_and_aggregate_status(packet, lines, status, reason):
    subject = packet.add(*lines, kind="inspection")
    del packet.admission[packet.subject.version_id]
    report = run(packet, packet.request.model_copy(update={"documents": (subject, packet.annex)}))
    assert report["results"][0]["decision"] == {"status": status, "reason": reason}
    assert report["results"][1]["decision"]["status"] == "match"
    assert report["status"] == status
    assert report["complete"] == (status == "mismatch")


def test_disagreement_with_reference_is_unknown(packet):
    reference = packet.add("Voltage limit: at most 25 V", "Safety class: A1", kind="specification")
    del packet.admission[packet.reference.version_id]
    manifest = packet.manifest.return_value
    packet.manifest.return_value = replace(manifest, requirements=tuple(
        replace(item, version_ids=frozenset({reference.version_id})) for item in manifest.requirements
    ))
    report = run(packet)
    assert report["status"] == "unknown"
    assert "reference_disagrees_with_publication" in report["results"][0]["unavailable"].values()


@pytest.mark.parametrize(("second_value", "reason"), [
    ("24 V", "ambiguous_subject_field"),
    ("", "unconfirmed_document_facts"),
])
def test_cannot_select_one_of_multiple_declarations(packet, second_value, reason):
    duplicate = packet.add(f"Measured voltage: {second_value}", "Class: A1", kind="annex")
    del packet.admission[packet.annex.version_id]
    request = packet.request.model_copy(update={"documents": (packet.subject, duplicate)})
    report = run(packet, request)
    assert report["status"] == "unknown"
    assert report["results"][0]["decision"] == {"status": "unknown", "reason": reason}


@pytest.mark.parametrize("tamper", ["anchor", "value", "other_document"])
def test_claim_must_be_grounded_in_its_own_original(packet, monkeypatch, tamper):
    match = document_set.matching_claims

    def matching(sources, label):
        claims, blocked = match(sources, label)
        if label == "Measured voltage" and claims:
            claim, = claims
            citation = claim.citation
            if tamper == "anchor":
                claim = replace(claim, citation=replace(citation, anchor=replace(citation.anchor, start=1)))
            elif tamper == "value":
                claim = replace(claim, raw_value="23 V")
            else:
                # This is a genuine claim from the annex, outside the selected source map.
                other = packet.metadata[packet.annex.version_id][4]
                sources, _ = document_set.original_sources(document_set.parse_document(packet.originals[other]))
                claim = match({item.id: item for item in sources}, "Class")[0][0]
            return (claim,), blocked
        return claims, blocked

    monkeypatch.setattr(document_set, "matching_claims", matching)
    report = run(packet)
    assert report["status"] == "unknown"
    assert report["results"][0]["decision"]["reason"] == "unconfirmed_document_facts"


def test_unrecognized_dsl_schema_fails_closed(packet, monkeypatch):
    monkeypatch.setattr(validation, "_DSL_VERSION", 2)
    with pytest.raises(DocumentError) as error:
        run(packet)
    assert error.value.code == "validation_profile_incompatible"
    packet.storage.read.assert_not_called()


def test_validator_failure_is_unknown(packet, monkeypatch):
    scalar = replace(SCALAR_COMPARISON, run=Mock(side_effect=RuntimeError("private message")))
    compile_program = validation.compile_program
    registry = ValidatorRegistry((scalar,))
    monkeypatch.setattr(validation, "compile_program", lambda source: compile_program(source, registry))
    report = run(packet)
    assert report["status"] == "unknown" and not report["complete"]
    assert report["results"][0]["decision"] == {"status": "unknown", "reason": "validator_error"}
    assert "private message" not in json.dumps(report)


def test_api_accepts_only_ids_and_server_identity(packet):
    app = create_app(packet.settings)
    app.state.validation_service = packet.service
    app.include_router(router)
    payload = packet.request.model_dump(mode="json")
    with TestClient(app) as client:
        url = "/v1/validation-runs"
        assert client.post(url, json=payload, headers={"X-Subject": packet.actor.subject}).status_code == 401
        app.dependency_overrides[verified_identity] = lambda: packet.actor
        for field in ("dsl", "facts", "may_read_references"):
            result = client.post(url, json={**payload, field: {"secret": "client data"}})
            assert result.status_code == 422 and result.json()["detail"]["code"] == "validation_request_extra"
            assert "client data" not in result.text
        too_large = client.post(url, content=b" " * 8193, headers={"Content-Type": "application/json"})
        assert too_large.status_code == 413
        result = client.post(url, json=payload)
        assert result.status_code == 201 and result.headers["cache-control"] == "no-store"
        report_url = f"{url}/{result.json()['run_id']}"
        assert client.get(report_url).json() == result.json()
        app.dependency_overrides[verified_identity] = lambda: replace(packet.actor, subject="other-reader")
        assert client.get(report_url).status_code == 404
        app.dependency_overrides[verified_identity] = lambda: replace(packet.actor, organization_id=uuid4())
        assert client.get(report_url).status_code == 404


def test_api_database_outage_does_not_deliver_saved_result(packet):
    report = run(packet)
    packet.primary.connect.side_effect = OperationalError("private_sql", {}, Exception("private_host"))
    app = create_app(packet.settings)
    app.state.validation_service = packet.service
    app.include_router(router)
    app.dependency_overrides[verified_identity] = lambda: packet.actor
    with TestClient(app) as client:
        url = "/v1/validation-runs"
        for response in (client.post(url, json=packet.request.model_dump(mode="json")),
                         client.get(f"{url}/{report['run_id']}")):
            assert response.status_code == 503
            assert response.json()["detail"]["code"] == "validation_database_failed"
            assert "private" not in response.text
