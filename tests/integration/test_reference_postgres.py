"""Opt-in PostgreSQL tests using a fresh schema inside an explicitly named test DB."""

import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.schema import DropSchema

from backend.api.references import router, verified_identity
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.documents.security import DOCX_MIME
from backend.extraction.service import run_extraction, source_ref
from backend.extraction.sources import load_sources
from backend.main import create_app
from backend.references.database import postgres_url, registry_sessions
from backend.references.models import DocumentVersion, Extraction, ParameterEvidence
from backend.references.roles import grant_runtime
from backend.references.schemas import DocumentCreate, ExtractionRequest
from backend.references.service import Identity, ReferenceRegistry
from backend.references.storage import LocalOriginalStorage, sha256
from evaluation.b1_corpus import corpus, paragraphs
from evaluation.b1_extraction import mock_transport


pytestmark = pytest.mark.external
ACTOR = Identity("fixture-reviewer", may_manage_references=True, may_read_references=True)
ALEMBIC = Path(__file__).resolve().parents[2] / "backend/references/alembic.ini"


@pytest.fixture(scope="module")
def sessions():
    dsn = os.getenv("C1_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set C1_TEST_DATABASE_URL to an isolated PostgreSQL database ending in _test")
    url = postgres_url(dsn)
    if not url.database.endswith("_test"):
        pytest.fail("C1_TEST_DATABASE_URL must name a dedicated database ending in _test")
    schema = f"test_c1_{uuid4().hex}"
    migrator, runtime = f"{schema}_m", f"{schema}_r"
    base = create_engine(url, hide_parameters=True)
    with base.begin() as conn:
        for role in (migrator, runtime):
            conn.exec_driver_sql(f"CREATE ROLE {role} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE")
        conn.exec_driver_sql(f"CREATE SCHEMA {schema} AUTHORIZATION {migrator}")
    migration_engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -crole={migrator}"},
                                     hide_parameters=True)
    runtime_engine = create_engine(url, connect_args={"options": f"-csearch_path={schema} -crole={runtime}"},
                                   hide_parameters=True)

    def migrate():
        config = Config(str(ALEMBIC))
        with migration_engine.begin() as conn:
            config.attributes["connection"] = conn
            command.upgrade(config, "head")
            grant_runtime(conn, role=runtime, schema=schema)

    try:
        migrate()
        yield SimpleNamespace(factory=registry_sessions(runtime_engine), migrate=migrate, schema=schema,
                              engine=runtime_engine, migrator=registry_sessions(migration_engine))
    finally:
        runtime_engine.dispose()
        migration_engine.dispose()
        with base.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))
            for role in (runtime, migrator):
                conn.exec_driver_sql(f"DROP ROLE {role}")
        base.dispose()


@pytest.fixture
def registry(sessions, tmp_path, llm_settings):
    return ReferenceRegistry(sessions.factory, LocalOriginalStorage(tmp_path), llm_settings)


def create_document(registry):
    return registry.create_document(DocumentCreate(title="Controller", document_type="Specification"))


def upload(registry, doc, number, data):
    return registry.upload(doc.id, number, "reference.docx", DOCX_MIME, data)[0]


def test_postgres_api_crud_upload_identity_and_archive(registry, monkeypatch, valid_docx):
    app = create_app(Settings(_env_file=None))
    app.include_router(router)
    app.state.reference_registry = registry
    app.dependency_overrides[verified_identity] = lambda: ACTOR
    prefix = "/reference-documents"
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        body = {"title": "Controller", "document_type": "Specification"}
        response = client.post(prefix, json=body)
        assert response.status_code == 201
        path = f"{prefix}/{response.json()['id']}"
        assert client.get(path).json()["title"] == "Controller"
        assert client.put(path, json={**body, "title": "Controller revised"}).status_code == 200
        assert any(row["title"] == "Controller revised" for row in client.get(prefix).json())
        empty = client.post(prefix, json=body).json()
        assert client.delete(f"{prefix}/{empty['id']}").status_code == 204
        assert client.get(f"{prefix}/{empty['id']}").status_code == 404
        upload_path = f"{path}/versions"
        files = {"file": ("sample.docx", valid_docx, DOCX_MIME)}
        assert client.post(upload_path, data={"version_number": " "}, files=files).status_code == 422
        first = client.post(upload_path, data={"version_number": "r1"}, files=files)
        assert first.status_code == 201
        replay = client.post(upload_path, data={"version_number": "r1"}, files=files)
        assert replay.status_code == 200 and replay.json()["id"] == first.json()["id"]
        second = client.post(upload_path, data={"version_number": "r2"},
                             files={"file": ("sample.docx", paragraphs("Power: 1 W"), DOCX_MIME)})
        assert second.status_code == 201 and len(client.get(upload_path).json()) == 2
        version_path = f"{prefix}/versions/{first.json()['id']}"
        assert client.get(version_path + "/original").content == valid_docx
        assert client.delete(path).status_code == 409
        del app.dependency_overrides[verified_identity]
        assert client.post(version_path + "/approve", json={"expected_active_version_id": None}).status_code == 401
        monkeypatch.setitem(app.dependency_overrides, verified_identity, lambda: ACTOR)
        assert client.post(version_path + "/archive").status_code == 409
        assert client.post(version_path + "/approve", json={"expected_active_version_id": None}).status_code == 200
        assert client.get(path + "/current").json()["approved_by"] == ACTOR.subject
        assert client.post(version_path + "/archive").status_code == 200
        assert client.get(path + "/current").status_code == 404


def test_postgres_rollback_keeps_safe_file_and_idempotent_retry(registry, valid_docx):
    doc = create_document(registry)

    def fail(_session):
        raise RuntimeError("fixture commit failure")

    event.listen(registry.sessions, "before_commit", fail, once=True)
    with pytest.raises(RuntimeError, match="fixture commit failure"):
        upload(registry, doc, "r1", valid_docx)
    assert not registry.list_versions(doc.id, 100, 0)
    assert list(registry.storage.root.iterdir()) == [registry.storage.root / f"{sha256(valid_docx)}.docx"]
    first = upload(registry, doc, "r1", valid_docx)
    with pytest.raises(DocumentError) as conflict:
        upload(registry, doc, "r1", paragraphs("Power: 2 W"))
    assert conflict.value.status_code == 409
    assert registry.download(first.id) == valid_docx
    (registry.storage.root / first.storage_key).write_bytes(b"corrupt")
    with pytest.raises(DocumentError) as corrupt:
        registry.download(first.id)
    assert corrupt.value.code == "reference_integrity"


def test_parallel_approvals_use_compare_and_swap(registry, valid_docx):
    doc = create_document(registry)
    initial = upload(registry, doc, "r1", valid_docx)
    first = upload(registry, doc, "r2", paragraphs("Power: 1 W"))
    second = upload(registry, doc, "r3", paragraphs("Power: 2 W"))
    registry.approve(initial.id, None, ACTOR)
    start = Barrier(2, timeout=5)

    def approve(target):
        start.wait()
        try:
            return registry.approve(target, initial.id, ACTOR).id
        except DocumentError as exc:
            assert exc.code == "reference_active_changed"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(approve, (first.id, second.id)))
    winner, = (value for value in outcomes if value is not None)
    assert registry.current(doc.id).id == winner
    assert registry.get_version(initial.id).status == "archived"
    assert registry.approve(winner, initial.id, ACTOR).id == winner
    with registry.sessions() as session:
        events = session.execute(text("select status, subject from reference_lifecycle_events "
                                      "where version_id = :target order by id"), {"target": initial.id}).all()
    assert events == [("approved", ACTOR.subject), ("archived", ACTOR.subject)]
    with pytest.raises(DBAPIError) as forbidden, registry.sessions.begin() as session:
        session.execute(update(DocumentVersion).where(DocumentVersion.id == winner).values(sha256="0" * 64))
    assert forbidden.value.orig.sqlstate == "42501"


def test_postgres_keeps_b1_results_with_evidence_and_freezes_approval(registry):
    case = next(case for case in corpus() if case.id == "table")
    sources, _ = load_sources(case.data, registry.settings, "ooxml")
    refs = {source_ref(source): source.id for source in sources if source.citable}
    calls = []

    def extract(data, settings, provider, **options):
        assert options == {"parser": "docling", "prompt_version": "b1-technical-v3",
                           "source_ref_mode": True, "structured_output": True}
        result = run_extraction(data, settings, provider, parser="ooxml",
                                source_ref_mode=True, structured_output=True,
                                transport=mock_transport(case, source_refs=refs))
        calls.append(result)
        if len(calls) == 2:
            result.status, result.fields = "failed", []
        return result

    registry.extractor = extract
    doc = create_document(registry)
    item = upload(registry, doc, "r1", case.data)
    request = ExtractionRequest(request_id=uuid4())
    completed = registry.extract(item.id, request)
    assert registry.extract(item.id, request).id == completed.id
    assert len(calls) == 1
    assert completed.model and completed.configuration["source_ref_mode"]
    assert completed.parameters[0].normalized_value == {"kind": "range", "minimum": "220", "maximum": "240"}
    assert completed.parameters[0].evidence.source_ref and completed.parameters[0].evidence.quote == case.gold[0].quote
    failed = registry.extract(item.id, ExtractionRequest(request_id=uuid4()))
    assert failed.status == "failed"
    assert registry.parameters(item.id).id == completed.id
    assert registry.parameters(item.id, failed.id).parameters == []
    assert registry.download(item.id) == case.data
    registry.approve(item.id, None, ACTOR)
    with pytest.raises(DocumentError) as frozen:
        registry.extract(item.id, ExtractionRequest(request_id=uuid4()))
    assert frozen.value.status_code == 409
    with pytest.raises(DBAPIError) as denied, registry.sessions.begin() as session:
        evidence = session.scalar(select(ParameterEvidence).where(
            ParameterEvidence.id == completed.parameters[0].evidence.id,
        ))
        evidence.quote = "tampered"
    assert denied.value.orig.sqlstate == "42501"
    for sql in ("UPDATE reference_parameters SET name = 'tampered'", "DELETE FROM reference_parameters",
                "DELETE FROM reference_extractions", "TRUNCATE reference_evidence",
                "INSERT INTO reference_lifecycle_events(version_id,status,subject) VALUES (NULL,'approved','fake')"):
        with pytest.raises(DBAPIError) as denied, registry.sessions.begin() as session:
            session.execute(text(sql))
        assert denied.value.orig.sqlstate == "42501"


def test_runtime_role_has_no_ddl_or_admin_options(sessions):
    with sessions.engine.connect() as conn:
        rights = conn.execute(text("""
            SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolinherit
            FROM pg_roles WHERE rolname = current_user
        """)).one()
        assert not any(rights)
        assert not conn.scalar(text("select has_schema_privilege(:schema, 'CREATE')"), {"schema": sessions.schema})
        assert not conn.scalar(text(
            "select has_sequence_privilege('reference_lifecycle_events_id_seq', 'USAGE')"
        ))
        assert not conn.scalar(text("select has_parameter_privilege('session_replication_role', 'SET')"))
    with pytest.raises(DBAPIError) as denied, sessions.engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE forbidden (id int)")
    assert denied.value.orig.sqlstate == "42501"


def test_failed_replacement_rolls_back_archive_and_audit(registry, valid_docx):
    doc = create_document(registry)
    first = upload(registry, doc, "r1", valid_docx)
    second = upload(registry, doc, "r2", paragraphs("Power: 1 W"))
    registry.approve(first.id, None, ACTOR)

    def fail_after_approval(session, _context):
        if any(isinstance(item, DocumentVersion) and item.id == second.id and item.status == "approved"
               for item in session.dirty):
            raise RuntimeError("fixture replacement failed after archive")

    event.listen(registry.sessions, "after_flush", fail_after_approval)
    try:
        with pytest.raises(RuntimeError, match="after archive"):
            registry.approve(second.id, first.id, ACTOR)
    finally:
        event.remove(registry.sessions, "after_flush", fail_after_approval)
    assert registry.current(doc.id).id == first.id
    assert registry.get_version(second.id).status == "draft"
    with registry.sessions() as session:
        events = session.execute(text(
            "SELECT status FROM reference_lifecycle_events WHERE version_id IN (:first, :second)"
        ), {"first": first.id, "second": second.id}).scalars().all()
    assert events == ["approved"]


def test_extraction_cannot_commit_after_concurrent_approval(registry):
    case = corpus()[0]
    started, resume = Event(), Event()
    sources, _ = load_sources(case.data, registry.settings, "ooxml")
    refs = {source_ref(source): source.id for source in sources if source.citable}

    def extract(data, settings, provider, **options):
        started.set()
        assert resume.wait(timeout=10)
        options["parser"] = "ooxml"
        return run_extraction(data, settings, provider, transport=mock_transport(case, source_refs=refs), **options)

    registry.extractor = extract
    item = upload(registry, create_document(registry), "r1", case.data)
    with ThreadPoolExecutor(max_workers=1) as pool:
        in_flight = pool.submit(registry.extract, item.id, ExtractionRequest(request_id=uuid4()))
        try:
            assert started.wait(timeout=10)
            registry.approve(item.id, None, ACTOR)
        finally:
            resume.set()
        with pytest.raises(DocumentError) as frozen:
            in_flight.result(timeout=10)
    assert frozen.value.code == "reference_version_frozen"
    with registry.sessions() as session:
        assert session.scalar(text("SELECT count(*) FROM reference_extractions WHERE version_id = :id"), {"id": item.id}) == 0
    with pytest.raises(DBAPIError) as denied, registry.sessions.begin() as session:
        session.add(Extraction(
            version_id=item.id, request_id=uuid4(), status="failed", usable=False, provider="ollama",
            prompt_version="fixture", extractor_version="fixture", schema_version="fixture",
            configuration={}, issues=[],
        ))
    assert denied.value.orig.sqlstate == "23514"


def test_repeated_migration_and_reopened_registry_keep_data(sessions, registry, valid_docx):
    document = create_document(registry)
    item = upload(registry, document, "r1", valid_docx)
    registry.approve(item.id, None, ACTOR)
    sessions.migrate()
    sessions.migrate()
    sessions.engine.dispose()
    reopened = ReferenceRegistry(registry.sessions, LocalOriginalStorage(registry.storage.root), registry.settings)
    assert reopened.current(document.id).id == item.id
    assert reopened.download(item.id) == valid_docx
