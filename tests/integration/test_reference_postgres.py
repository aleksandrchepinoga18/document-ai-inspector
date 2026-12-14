"""Opt-in PostgreSQL tests using a fresh schema inside an explicitly named test DB."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import datetime, timezone
from functools import partial
from hashlib import sha256 as sha256_hash
from multiprocessing import get_context
from pathlib import Path
from secrets import token_hex
from threading import Barrier, Event
from time import perf_counter
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import httpx
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError, SQLAlchemyError

from postgres_fixture_support import (
    FixtureSafetyError, bind_engine, check_migration_scope, cleanup_run, connection_options, parse_target,
    provision_run, safe_diagnostic, verify_admin,
)

from backend.api.references import router, verified_identity
from backend.api.retrieval import router as retrieval_router
from backend.api.validation import router as validation_router
from backend.comparison import service as comparison
from backend.comparison import validation
from backend.comparison.admin import publish_manifest
from backend.comparison.catalog import Requirement, load_manifest
from backend.comparison.profile_admin import change_profile
from backend.comparison.profiles import ProfileDraft, ProfileInfo, ProfileRequirement, Rule
from backend.comparison.matching import Binding
from backend.comparison.validation_storage import PostgresValidationRunStore, cleanup_validation_runs
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.documents.security import DOCX_MIME, validate_docx
from backend.extraction.schemas import ExtractionResult
from backend.extraction.service import run_extraction, source_ref
from backend.extraction.sources import load_sources
from backend.main import create_app
from backend.references.database import (
    MANIFEST_READ_FUNCTION, MANIFEST_TABLES, MANIFEST_VIEW, MANIFEST_WRITE_FUNCTION, POLICY_WRITE_FUNCTION,
    PROFILE_TABLES, PROFILE_WRITE_FUNCTION, PROJECT_ORGANIZATION_FUNCTION, registry_sessions,
)
from backend.references.models import DocumentVersion, Extraction, ParameterEvidence, ReferenceDocument
from backend.references.roles import grant_runtime
from backend.references.schemas import DocumentCreate, ExtractionRequest
from backend.references.service import Identity, ReferenceRegistry
from backend.references.storage import LocalOriginalStorage, sha256
from backend.retrieval.indexer import IndexingError, configured_embeddings, reconcile_project
from backend.retrieval.qdrant import Qdrant, service_url
from backend.retrieval.policy import (
    PublicationPolicy, RetrievalCriteria, VersionRevision, check_eligible_versions, list_eligible_versions, replace_policy,
)
from backend.retrieval import search
from backend.retrieval.chunks import build_chunks
from evaluation.b1_corpus import corpus, paragraphs
from evaluation.b1_extraction import mock_transport
from evaluation.c2_hybrid_corpus import CASES
from evaluation import c2_rag_evaluation as rag_eval
from evaluation import c2_comparison as compare_eval


pytestmark = pytest.mark.external
ACTOR = Identity("fixture-reviewer", may_manage_references=True, may_read_references=True)
ALEMBIC = Path(__file__).resolve().parents[2] / "backend/references/alembic.ini"


@pytest.fixture(scope="module")
def sessions():
    dsn = os.getenv("C1_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set C1_TEST_DATABASE_URL for the approved PostgreSQL test instance.")
    try:
        target = parse_target(dsn, os.getenv("C1_RUNTIME_TEST_DATABASE_URL"), os.getenv("C1_TEST_SYSTEM_IDENTIFIER"))
    except FixtureSafetyError as exc:
        pytest.fail(safe_diagnostic(exc), pytrace=False)
    schema = f"test_c1_{uuid4().hex}"
    migrator, runtime, operator = f"{schema}_m", f"{schema}_r", f"{schema}_o"
    password = token_hex(24)
    base = create_engine(target.admin, connect_args=connection_options(), hide_parameters=True)
    probe = create_engine(target.runtime, connect_args=connection_options(), hide_parameters=True)
    engines = [probe]
    run = None

    def scoped_engine(url, actor):
        engine = create_engine(url, connect_args=connection_options(schema), hide_parameters=True,
                               pool_pre_ping=True)
        engines.append(engine)
        bind_engine(engine, base, target, stamp, actor, url.username, run)
        return engine

    def migrate(*, exercise_profile_acl_upgrade=False):
        config = Config(str(ALEMBIC))
        with migration_engine.begin() as conn:
            config.attributes["connection"] = conn
            config.attributes["version_table_schema"] = schema
            check_migration_scope(conn, schema, migrator)
            if exercise_profile_acl_upgrade:
                command.upgrade(config, "0006_industry_profiles")
                check_migration_scope(conn, schema, migrator, require_table=True)
                view = f"{schema}.reference_comparison_requirements"
                assert conn.scalar(text("SELECT has_table_privilege('c1_runtime', :view, 'SELECT')"), {"view": view}) is False
                conn.exec_driver_sql(f"GRANT SELECT ON {view} TO c1_runtime")
                conn.exec_driver_sql(f"GRANT SELECT (profile) ON {view} TO c1_runtime")
            command.upgrade(config, "head")
            check_migration_scope(conn, schema, migrator, require_table=True)
            grant_runtime(conn, role=runtime, schema=schema)
            conn.exec_driver_sql(f"GRANT USAGE ON SCHEMA {schema} TO {operator}")
            conn.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {schema}.{POLICY_WRITE_FUNCTION} TO {operator}")
            conn.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {schema}.{MANIFEST_WRITE_FUNCTION} TO {operator}")
            conn.exec_driver_sql(f"GRANT EXECUTE ON FUNCTION {schema}.{PROFILE_WRITE_FUNCTION} TO {operator}")

    try:
        try:
            with base.begin() as conn, probe.connect() as peer:
                stamp, pending = provision_run(conn, peer, target, schema, (migrator, runtime, operator), password)
            run = pending
            migration_engine = scoped_engine(target.admin, migrator)
            runtime_engine = scoped_engine(target.admin, runtime)
            writer = scoped_engine(target.admin.set(username=operator, password=password), operator)
            live = scoped_engine(target.runtime, "c1_runtime")
            migrate(exercise_profile_acl_upgrade=True)
        except (FixtureSafetyError, SQLAlchemyError) as exc:
            pytest.fail(f"PostgreSQL fixture setup ({schema}): {safe_diagnostic(exc)}", pytrace=False)
        yield SimpleNamespace(factory=registry_sessions(runtime_engine), migrate=migrate, schema=schema,
                              engine=runtime_engine, migrator=registry_sessions(migration_engine),
                              operator=operator, writer=writer, live=live, stamp=stamp, run=run)
    finally:
        try:
            for engine in engines:
                engine.dispose()
            if run is not None:
                with base.begin() as conn:
                    verify_admin(conn, target, stamp)
                    cleanup_run(conn, run)
        except (FixtureSafetyError, SQLAlchemyError) as exc:
            pytest.fail(f"PostgreSQL fixture cleanup ({schema}): {safe_diagnostic(exc)} "
                        "Review the retained schema and roles on the approved test instance.", pytrace=False)
        finally:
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


def test_postgres_keeps_b1_results_with_evidence_and_freezes_approval(registry, sessions, index_services):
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
    project = uuid4()
    authorize_operator(sessions, project, doc.id)
    policy = PublicationPolicy(project, "contract", "controller", datetime(2000, 1, 1, tzinfo=timezone.utc),
                               published=True)
    replace_policy(sessions.writer, item.id, policy, allowed_subjects=(ACTOR.subject,), expected_revision=None,
                   schema=sessions.schema)
    indexed = reconcile_project(sessions.engine, registry.storage, registry.settings,
                                index_services.qdrant, project, index_services.embedder)
    payloads = [point["payload"] for point in index_services.collections[indexed.collection]["points"].values()]
    evidence = completed.parameters[0].evidence
    payload = next(p for p in payloads if p["kind"] == "parameter" and p["parameter"]["evidence_id"] == str(evidence.id))
    assert payload["parameter"]["extraction_id"] == str(completed.id)
    assert payload["parameter"]["parameter_id"] == str(completed.parameters[0].id)
    assert payload["anchor"] == {"source_id": evidence.source_id, "start": evidence.quote_start, "end": evidence.quote_end}
    assert payload["text"] == evidence.quote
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


@pytest.fixture
def admission(sessions, registry, valid_docx):
    policy = PublicationPolicy(uuid4(), "contract", "controller", datetime(2000, 1, 1, tzinfo=timezone.utc),
                               published=True)
    criteria = RetrievalCriteria(policy.project_id, policy.authority, policy.scope)
    item = upload(registry, create_document(registry), "r1", valid_docx)
    reader = Identity("retrieval-reader", may_read_references=True)
    authorize_operator(sessions, policy.project_id, item.document_id)
    return SimpleNamespace(policy=policy, criteria=criteria, item=item, reader=reader,
                           engine=sessions.engine, writer=sessions.writer,
                           replace=partial(replace_policy, sessions.writer, schema=sessions.schema))


def authorize_operator(sessions, project, document_id=None):
    with sessions.migrator.begin() as session:
        session.execute(text("""
            INSERT INTO reference_policy_operators (project_id, operator_oid)
            SELECT :project, oid FROM pg_roles WHERE rolname = :operator
            ON CONFLICT DO NOTHING
        """), {"project": project, "operator": sessions.operator})
        if document_id is not None:
            session.execute(text("""
                INSERT INTO reference_policy_projects (document_id, project_id) VALUES (:document_id, :project)
            """), {"document_id": document_id, "project": project})


def test_retrieval_requires_approved_published_policy_and_explicit_acl(admission, registry):
    case = admission
    assert list_eligible_versions(case.engine, case.reader, case.criteria) == ()
    assert case.replace(case.item.id, case.policy, allowed_subjects=(case.reader.subject,),
                          expected_revision=None) == 1
    assert list_eligible_versions(case.engine, case.reader, case.criteria) == ()

    registry.approve(case.item.id, None, ACTOR)
    unconfigured = upload(registry, create_document(registry), "r1", registry.download(case.item.id))
    registry.approve(unconfigured.id, None, ACTOR)
    hit, = list_eligible_versions(case.engine, case.reader, case.criteria)
    assert (hit.version_id, hit.document_id, hit.policy_revision, hit.source_hash) == (
        case.item.id, case.item.document_id, 1, case.item.sha256,
    )
    assert list_eligible_versions(case.engine, Identity("stranger", may_read_references=True), case.criteria) == ()

    assert case.replace(case.item.id, case.policy, allowed_subjects=(), expected_revision=1) == 2
    assert list_eligible_versions(case.engine, case.reader, case.criteria) == ()
    assert case.replace(case.item.id, replace(case.policy, published=False),
                          allowed_subjects=(case.reader.subject,), expected_revision=2) == 3
    assert list_eligible_versions(case.engine, case.reader, case.criteria) == ()


def test_retrieval_filters_project_scope_authority_revision_and_validity(admission, registry, valid_docx, sessions):
    case = admission
    registry.approve(case.item.id, None, ACTOR)
    foreign = upload(registry, create_document(registry), "r1", valid_docx)
    registry.approve(foreign.id, None, ACTOR)
    assert foreign.sha256 == case.item.sha256
    other_project = uuid4()
    authorize_operator(sessions, other_project, foreign.document_id)
    case.replace(foreign.id, replace(case.policy, project_id=other_project),
                   allowed_subjects=("foreign-reader",), expected_revision=None)
    case.replace(case.item.id, case.policy, allowed_subjects=(case.reader.subject,),
                   expected_revision=None)

    assert list_eligible_versions(case.engine, case.reader, replace(case.criteria, project_id=other_project)) == ()
    assert list_eligible_versions(case.engine, case.reader, replace(case.criteria, scope="other")) == ()
    assert list_eligible_versions(case.engine, case.reader, replace(case.criteria, authority="other")) == ()
    assert list_eligible_versions(case.engine, case.reader, replace(case.criteria, revision="r0")) == ()
    assert [item.version_id for item in list_eligible_versions(
        case.engine, case.reader, replace(case.criteria, revision="r1"),
    )] == [case.item.id]

    candidate_pairs = (VersionRevision(foreign.id, 1), VersionRevision(case.item.id, 1))
    assert [item.version_id for item in check_eligible_versions(
        case.engine, case.reader, case.criteria, candidate_pairs,
    )] == [case.item.id]

    replacement = upload(registry, registry.get_document(case.item.document_id), "r2", valid_docx)
    with pytest.raises(DocumentError) as moved:
        case.replace(replacement.id, replace(case.policy, project_id=other_project),
                       allowed_subjects=(case.reader.subject,), expected_revision=None)
    assert moved.value.status_code == 403

    expired = replace(case.policy, valid_until=datetime(2001, 1, 1, tzinfo=timezone.utc))
    case.replace(case.item.id, expired, allowed_subjects=(case.reader.subject,), expected_revision=1)
    assert check_eligible_versions(case.engine, case.reader, case.criteria, (VersionRevision(case.item.id, 2),)) == ()
    future = replace(case.policy, valid_from=datetime(2099, 1, 1, tzinfo=timezone.utc))
    case.replace(case.item.id, future, allowed_subjects=(case.reader.subject,), expected_revision=2)
    assert list_eligible_versions(case.engine, case.reader, case.criteria) == ()


def test_retrieval_rechecks_after_replacement_and_archive(admission, registry, valid_docx):
    case = admission
    registry.approve(case.item.id, None, ACTOR)
    new = upload(registry, registry.get_document(case.item.document_id), "r2", valid_docx)
    case.replace(case.item.id, case.policy, allowed_subjects=(case.reader.subject,),
                   expected_revision=None)
    case.replace(new.id, case.policy, allowed_subjects=(case.reader.subject,), expected_revision=None)
    pairs = (VersionRevision(case.item.id, 1), VersionRevision(new.id, 1))
    assert [item.version_id for item in check_eligible_versions(
        case.engine, case.reader, case.criteria, pairs,
    )] == [case.item.id]

    registry.approve(new.id, case.item.id, ACTOR)
    assert [item.version_id for item in check_eligible_versions(
        case.engine, case.reader, case.criteria, pairs,
    )] == [new.id]
    registry.archive(new.id, ACTOR)
    assert check_eligible_versions(case.engine, case.reader, case.criteria, pairs) == ()


def test_retrieval_policy_change_is_atomic_and_rejects_stale_writers(admission, registry):
    case = admission
    registry.approve(case.item.id, None, ACTOR)
    case.replace(case.item.id, case.policy, allowed_subjects=(case.reader.subject,),
                   expected_revision=None)
    committing, resume = Event(), Event()
    new_reader = Identity("replacement-reader", may_read_references=True)
    old_pair = (VersionRevision(case.item.id, 1),)
    new_pair = (VersionRevision(case.item.id, 2),)

    def pause_commit(_conn):
        committing.set()
        assert resume.wait(timeout=10)

    event.listen(case.writer, "commit", pause_commit)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            changed = pool.submit(case.replace, case.item.id, case.policy,
                                  allowed_subjects=(new_reader.subject,), expected_revision=1)
            try:
                assert committing.wait(timeout=10)
                stale = pool.submit(case.replace, case.item.id, case.policy,
                                    allowed_subjects=(case.reader.subject,), expected_revision=1)
                assert check_eligible_versions(case.engine, case.reader, case.criteria, old_pair)
                assert check_eligible_versions(case.engine, new_reader, case.criteria, new_pair) == ()
            finally:
                resume.set()
            assert changed.result(timeout=10) == 2
            with pytest.raises(DocumentError) as conflict:
                stale.result(timeout=10)
            assert conflict.value.code == "reference_policy_changed"
    finally:
        event.remove(case.writer, "commit", pause_commit)

    assert check_eligible_versions(case.engine, case.reader, case.criteria, new_pair) == ()
    assert check_eligible_versions(case.engine, new_reader, case.criteria, old_pair) == ()
    assert check_eligible_versions(case.engine, new_reader, case.criteria, new_pair)


def test_manifest_publication_is_atomic_and_audited(admission, registry, sessions):
    case = admission
    registry.approve(case.item.id, None, ACTOR)
    case.replace(case.item.id, case.policy, allowed_subjects=(case.reader.subject,), expected_revision=None)
    entry = Requirement(uuid4(), "Voltage", "Required voltage", "numeric", frozenset({case.item.id}))
    publish = partial(publish_manifest, case.writer, case.criteria, schema=sessions.schema)
    assert load_manifest(case.engine, case.criteria, case.reader) is None
    assert publish((entry,), expected_revision=None) == 1
    first = load_manifest(case.engine, case.criteria, case.reader)
    assert first.requirements == (entry,)
    competing = replace(entry, input_name="Voltage at terminal")
    committing, resume = Event(), Event()

    def pause_commit(_conn):
        committing.set()
        assert resume.wait(timeout=10)

    event.listen(case.writer, "commit", pause_commit)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            winner = pool.submit(publish, (competing,), expected_revision=1)
            try:
                assert committing.wait(timeout=10)
                stale = pool.submit(publish, (entry,), expected_revision=1)
                assert load_manifest(case.engine, case.criteria, case.reader) == first
            finally:
                resume.set()
            assert winner.result(timeout=10) == 2
            with pytest.raises(DocumentError) as changed:
                stale.result(timeout=10)
            assert changed.value.code == "comparison_manifest_changed"
    finally:
        event.remove(case.writer, "commit", pause_commit)
    second = load_manifest(case.engine, case.criteria, case.reader)
    assert second.id == first.id and second.revision == 2 and second.requirements == (competing,)
    with sessions.migrator() as session:
        history = session.execute(text("""
            SELECT revision, published_by, published_by_oid, published_at, input_name
            FROM reference_comparison_revisions JOIN reference_comparison_items USING (manifest_id, revision)
            ORDER BY revision
        """)).all()
    assert [(row.revision, row.published_by, row.input_name) for row in history] == [
        (1, sessions.operator, entry.input_name), (2, sessions.operator, competing.input_name),
    ]
    assert all(row.published_by_oid and row.published_at for row in history)


@pytest.mark.parametrize(("industry", "raw", "data_type", "expected"), [
    ("engineering", "24 V", "decimal", "24"),
    ("procurement", "Поставка по заявке", "text", "Поставка по заявке"),
    ("hr", "да", "boolean", True),
])
def test_industry_profile_lifecycle_and_isolation(admission, registry, sessions, index_services,
                                                 industry, raw, data_type, expected):
    case = admission
    organization = uuid4()
    reader = replace(case.reader, organization_id=organization)
    data = rag_eval.make_docx(f"Параметр: {raw}")
    version = upload(registry, create_document(registry), "r1", data)
    authorize_operator(sessions, case.criteria.project_id, version.document_id)
    with sessions.migrator.begin() as session:
        session.execute(text("INSERT INTO reference_project_organizations VALUES (:project, :org)"),
                        {"project": case.criteria.project_id, "org": organization})
    registry.approve(version.id, None, ACTOR)
    case.replace(version.id, case.policy, allowed_subjects=(case.reader.subject,), expected_revision=None)
    item = ProfileRequirement(requirement_id=uuid4(), input_name="Параметр", reference_name="Параметр",
                              version_ids=(version.id,), specification=Rule(
                                  data_type=data_type, operation="exact", expected=expected,
                                  unit="V" if data_type == "decimal" else None,
                              ))
    profile = ProfileDraft(profile=ProfileInfo(organization_id=organization, industry=industry, name="Profile"),
                           requirements=(item,))
    change = partial(change_profile, case.writer, case.criteria, organization, schema=sessions.schema)
    with pytest.raises(DocumentError) as forbidden:
        change_profile(case.writer, case.criteria, uuid4(), "draft", draft=profile, expected_revision=None,
                       schema=sessions.schema)
    assert forbidden.value.status_code == 403
    with pytest.raises(DocumentError) as foreign:
        change_profile(case.writer, replace(case.criteria, project_id=uuid4()), organization, "draft",
                       draft=profile, expected_revision=None, schema=sessions.schema)
    assert foreign.value.status_code == 403
    with pytest.raises(DBAPIError) as malformed, case.writer.begin() as conn:
        payload = profile.model_dump(mode="json")
        payload["requirements"][0]["specification"]["operation"] = "run_sql"
        conn.execute(text(f"""
            SELECT {sessions.schema}.reference_change_profile('draft', :project, :org, 'contract',
                'controller', NULL, NULL, CAST(:payload AS jsonb))
        """), {"project": case.criteria.project_id, "org": organization, "payload": json.dumps(payload)})
    assert malformed.value.orig.sqlstate == "22023"
    draft = change("draft", draft=profile, expected_revision=None)
    if industry == "engineering":
        gate = Barrier(2)

        def update_draft():
            gate.wait(timeout=10)
            return change("draft", draft=profile, expected_revision=None, draft_id=UUID(draft["draft_id"]))

        with ThreadPoolExecutor(max_workers=2) as pool:
            updates = [pool.submit(update_draft) for _ in range(2)]
            accepted = []
            rejected = []
            for attempt in updates:
                try:
                    accepted.append(attempt.result(timeout=10))
                except DocumentError as exc:
                    rejected.append(exc.status_code)
        assert len(accepted) == 1 and rejected == [409]
        draft, = accepted
    assert load_manifest(case.engine, case.criteria, reader) is None
    with pytest.raises(DocumentError) as legacy:
        publish_manifest(case.writer, case.criteria,
                         (Requirement(item.requirement_id, item.input_name, item.reference_name, "identifier",
                                      frozenset(item.version_ids)),), expected_revision=None, schema=sessions.schema)
    assert legacy.value.status_code == 403
    with pytest.raises(DocumentError) as stale:
        change("publish", expected_revision=None, draft_id=uuid4())
    assert stale.value.status_code == 409
    assert change("publish", expected_revision=None, draft_id=UUID(draft["draft_id"]))["revision"] == 1
    first = load_manifest(case.engine, case.criteria, reader)
    assert first.id == UUID(draft["profile_id"]) and first.profile == profile.profile
    assert first.requirements[0].specification == item.specification
    reconcile_project(case.engine, registry.storage, registry.settings, index_services.qdrant,
                      case.criteria.project_id, index_services.embedder)
    extracted = ExtractionResult(document_sha256=sha256(data), parser="ooxml", provider="test",
                                 extractor_version="test", prompt_version="b1-technical-v3", status="completed")
    options = dict(primary=case.engine, storage=registry.storage, settings=registry.settings, criteria=case.criteria,
                   qdrant=index_services.qdrant, embedder=index_services.embedder)
    with pytest.raises(DocumentError) as denied:
        comparison.compare_document(data, extracted, (), identity=replace(reader, organization_id=uuid4()), **options)
    assert denied.value.status_code == 403
    report = comparison.compare_document(data, extracted, (), identity=reader, **options)
    assert report.status == "match" and report.manifest.revision == 1
    different = {"engineering": "25", "procurement": "Поставка по графику", "hr": False}[industry]
    divergent = item.model_copy(update={"specification": item.specification.model_copy(update={"expected": different})})
    second_profile = profile.model_copy(update={
        "profile": profile.profile.model_copy(update={"name": "Second"}),
        "requirements": (divergent,),
    })
    saved = change("draft", draft=second_profile, expected_revision=1)
    assert load_manifest(case.engine, case.criteria, reader) == first
    assert change("publish", expected_revision=1, draft_id=UUID(saved["draft_id"]))["revision"] == 2
    assert comparison.compare_document(data, extracted, (), identity=reader, **options).status == "unknown"
    with pytest.raises(DocumentError) as old:
        comparison.revalidate_comparison(case.engine, reader, report)
    assert old.value.status_code == 409
    change("archive", expected_revision=2)
    assert load_manifest(case.engine, case.criteria, reader) is None
    assert comparison.compare_document(data, extracted, (), identity=reader, **options).status == "unknown"
    with sessions.migrator() as session:
        historical = session.execute(text("""
            SELECT revision, profile->>'name' AS name FROM reference_comparison_revisions
            WHERE manifest_id = :id ORDER BY revision
        """), {"id": first.id}).all()
    assert historical == [(1, "Profile"), (2, "Second")]


@pytest.mark.parametrize("sql", [
    "SELECT * FROM reference_profile_events",
    "SELECT profile, specification FROM reference_comparison_requirements",
    "INSERT INTO reference_project_organizations VALUES (NULL, NULL)",
    "UPDATE reference_comparison_items SET specification = NULL",
    "SELECT reference_change_profile(NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)",
])
def test_runtime_cannot_manage_profiles(sessions, sql):
    with pytest.raises(DBAPIError) as rejected, sessions.engine.begin() as conn:
        conn.execute(text(sql))
    assert rejected.value.orig.sqlstate == "42501"


def test_real_c1_runtime_reads_only_admitted_profile(admission, registry, sessions):
    case = admission
    organization = uuid4()
    reader = replace(case.reader, organization_id=organization)
    other_reader = replace(reader, subject="profile-other-project-member")
    other_document = upload(registry, create_document(registry), "r1", rag_eval.make_docx("Ток: 2 A"))
    authorize_operator(sessions, case.criteria.project_id, other_document.document_id)
    registry.approve(other_document.id, None, ACTOR)
    case.replace(other_document.id, case.policy, allowed_subjects=(other_reader.subject,), expected_revision=None)
    registry.approve(case.item.id, None, ACTOR)
    case.replace(case.item.id, case.policy, allowed_subjects=(reader.subject,), expected_revision=None)
    with sessions.migrator.begin() as session:
        session.execute(text("INSERT INTO reference_project_organizations (project_id, organization_id) VALUES (:p, :o)"),
                        {"p": case.criteria.project_id, "o": organization})
        session.execute(text(f"GRANT USAGE ON SCHEMA {sessions.schema} TO c1_runtime"))
        # No grant-runtime call for this login. The new function grant comes from migration 0007.
    item = ProfileRequirement(requirement_id=uuid4(), input_name="Ток", reference_name="Ток",
                              version_ids=(case.item.id,),
                              specification=Rule(data_type="decimal", operation="exact", expected="2", unit="A"))
    draft = ProfileDraft(profile=ProfileInfo(organization_id=organization, industry="engineering", name="Runtime read"),
                         requirements=(item,))
    change = partial(change_profile, case.writer, case.criteria, organization, schema=sessions.schema)
    engine = sessions.live
    try:
        with engine.connect() as conn:
            assert tuple(conn.execute(text("SELECT current_user, session_user")).one()) == ("c1_runtime", "c1_runtime")
        for relation in ("reference_comparison_requirements", "reference_profile_events", "reference_comparison_items"):
            with pytest.raises(DBAPIError) as direct, engine.begin() as conn:
                conn.execute(text(f"SELECT * FROM {relation}"))
            assert direct.value.orig.sqlstate == "42501"
        pending = change("draft", draft=draft, expected_revision=None)
        assert load_manifest(engine, case.criteria, reader) is None
        change("publish", expected_revision=None, draft_id=UUID(pending["draft_id"]))
        loaded = load_manifest(engine, case.criteria, reader)
        assert loaded.profile == draft.profile and loaded.requirements[0].specification == item.specification
        assert loaded.requirements[0].version_ids == frozenset({case.item.id})
        for denied in (other_reader, replace(reader, organization_id=uuid4()), replace(reader, organization_id=None)):
            assert load_manifest(engine, case.criteria, denied) is None
        for unavailable in (replace(case.criteria, project_id=uuid4()), replace(case.criteria, scope="wrong"),
                            replace(case.criteria, revision="wrong")):
            assert load_manifest(engine, unavailable, reader) is None
        case.replace(case.item.id, case.policy, allowed_subjects=(other_reader.subject,), expected_revision=1)
        assert load_manifest(engine, case.criteria, reader) is None
        case.replace(case.item.id, replace(case.policy, published=False), allowed_subjects=(reader.subject,),
                     expected_revision=2)
        assert load_manifest(engine, case.criteria, reader) is None
        case.replace(case.item.id, case.policy, allowed_subjects=(reader.subject,), expected_revision=3)
        assert load_manifest(engine, case.criteria, reader) == loaded
        registry.archive(case.item.id, ACTOR)
        assert load_manifest(engine, case.criteria, reader) is None
        change("archive", expected_revision=1)
        assert load_manifest(engine, case.criteria, reader) is None
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def security_sessions(request):
    if not os.getenv("C1_TEST_DATABASE_URL"):
        pytest.fail("Set C1_TEST_DATABASE_URL for the approved PostgreSQL test instance.", pytrace=False)
    sessions = request.getfixturevalue("sessions")
    with sessions.migrator.begin() as session:
        grant_runtime(session.connection(), schema=sessions.schema)
    return SimpleNamespace(sessions=sessions, engine=sessions.live)


@pytest.fixture
def security_packet(security_sessions, tmp_path):
    sessions, engine = security_sessions.sessions, security_sessions.engine
    settings = Settings(_env_file=None, reference_database_url="")
    storage = LocalOriginalStorage(tmp_path)
    registry = ReferenceRegistry(registry_sessions(engine), storage, settings)
    project, organization = uuid4(), uuid4()
    reader = Identity(f"reader-{uuid4()}", may_read_references=True, organization_id=organization)
    policy = PublicationPolicy(project, "contract", "security", datetime(2000, 1, 1, tzinfo=timezone.utc), published=True)
    criteria = RetrievalCriteria(project, policy.authority, policy.scope)
    with sessions.migrator.begin() as session:
        session.execute(text("INSERT INTO reference_project_organizations VALUES (:project, :org)"),
                        {"project": project, "org": organization})
    set_policy = partial(replace_policy, sessions.writer, schema=sessions.schema)

    def register(line):
        version = upload(registry, create_document(registry), "r1", paragraphs(line))
        authorize_operator(sessions, project, version.document_id)
        registry.approve(version.id, None, ACTOR)
        assert set_policy(version.id, policy, allowed_subjects=(reader.subject,), expected_revision=None) == 1
        return version

    reference = register("Expected voltage: at most 24 V")
    supporting = register("Expected voltage: at most 24 V")
    subject = register("Measured voltage: 24000 mV")
    requirement = ProfileRequirement(
        requirement_id=uuid4(), input_name="Measured voltage", reference_name="Expected voltage",
        version_ids=(reference.id, supporting.id),
        specification=Rule(data_type="decimal", operation="maximum", maximum="24", unit="V"),
    )
    profile = ProfileDraft(profile=ProfileInfo(organization_id=organization, industry="engineering", name="Security"),
                           requirements=(requirement,))
    change = partial(change_profile, sessions.writer, criteria, organization, schema=sessions.schema)
    pending = change("draft", draft=profile, expected_revision=None)

    def publish():
        return change("publish", expected_revision=None, draft_id=UUID(pending["draft_id"]))

    def republish():
        draft = change("draft", draft=profile, expected_revision=1)
        assert change("publish", expected_revision=1, draft_id=UUID(draft["draft_id"]))["revision"] == 2

    def revoke():
        assert set_policy(reference.id, policy, allowed_subjects=(), expected_revision=1) == 2

    def select_document(version):
        return {"document_id": str(version.document_id), "version_id": str(version.id)}

    payload = {"organization_id": str(organization), "project_id": str(project), "profile_id": pending["profile_id"],
               "authority": criteria.authority, "scope": criteria.scope, "documents": [select_document(subject)]}
    app = create_app(settings)
    app.state.reference_registry = registry
    app.state.validation_service = validation.ValidationService(engine, storage, settings)
    app.include_router(router)
    app.include_router(validation_router)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        yield SimpleNamespace(
            client=client, app=app, reader=reader, payload=payload, engine=engine, storage=storage,
            sessions=sessions, criteria=criteria, registry=registry, reference=reference, subject=subject,
            register=register, publish=publish, republish=republish, revoke=revoke, select_document=select_document,
            url="/v1/validation-runs", requirement=requirement,
        )


@pytest.mark.postgres_security
def test_security_runtime_catalog_privileges(security_packet):
    case = security_packet
    for relation in (*MANIFEST_TABLES, MANIFEST_VIEW, *PROFILE_TABLES, "reference_policy_operators"):
        with pytest.raises(DBAPIError) as rejected, case.engine.begin() as conn:
            conn.execute(text(f"SELECT * FROM {relation} WHERE false"))
        assert rejected.value.orig.sqlstate == "42501"
    with case.engine.begin() as conn:
        for signature in (POLICY_WRITE_FUNCTION, MANIFEST_WRITE_FUNCTION, PROFILE_WRITE_FUNCTION):
            assert conn.scalar(text("SELECT has_function_privilege(:signature, 'EXECUTE')"),
                               {"signature": signature}) is False
        for signature in (MANIFEST_READ_FUNCTION, PROJECT_ORGANIZATION_FUNCTION):
            assert conn.scalar(text("SELECT has_function_privilege(:signature, 'EXECUTE')"),
                               {"signature": signature}) is True
    with case.sessions.writer.begin() as conn:
        for signature in (MANIFEST_READ_FUNCTION, PROJECT_ORGANIZATION_FUNCTION):
            assert conn.scalar(text("SELECT has_function_privilege(:signature, 'EXECUTE')"),
                               {"signature": f"{case.sessions.schema}.{signature}"}) is False
    assert load_manifest(case.engine, case.criteria, case.reader) is None
    case.publish()
    assert load_manifest(case.engine, case.criteria, case.reader).requirements[0].id == case.requirement.requirement_id
    for denied in (replace(case.reader, organization_id=uuid4()), replace(case.reader, organization_id=None)):
        assert list_eligible_versions(case.engine, denied, case.criteria) == ()
        assert load_manifest(case.engine, case.criteria, denied) is None
    assert list_eligible_versions(case.engine, case.reader, replace(case.criteria, project_id=uuid4())) == ()
    foreign_project, foreign_org = uuid4(), uuid4()
    foreign = upload(case.registry, create_document(case.registry), "r1", paragraphs("Foreign document: A1"))
    authorize_operator(case.sessions, foreign_project, foreign.document_id)
    with case.sessions.migrator.begin() as session:
        session.execute(text("INSERT INTO reference_project_organizations VALUES (:project, :org)"),
                        {"project": foreign_project, "org": foreign_org})
    case.registry.approve(foreign.id, None, ACTOR)
    criteria = replace(case.criteria, project_id=foreign_project)
    policy = PublicationPolicy(foreign_project, criteria.authority, criteria.scope,
                               datetime(2000, 1, 1, tzinfo=timezone.utc), published=True)
    replace_policy(case.sessions.writer, foreign.id, policy, allowed_subjects=(case.reader.subject,),
                   expected_revision=None, schema=case.sessions.schema)
    assert list_eligible_versions(case.engine, case.reader, criteria) == ()
    admitted, = list_eligible_versions(case.engine, replace(case.reader, organization_id=foreign_org), criteria)
    assert admitted.document_id == foreign.document_id


@pytest.mark.postgres_security
def test_security_validation_http_and_evidence(security_packet):
    case = security_packet
    assert case.client.post(case.url, json=case.payload).status_code == 401
    case.app.dependency_overrides[verified_identity] = lambda: case.reader
    assert case.client.post(case.url, json=case.payload).status_code == 404
    assert case.client.get(f"/reference-documents/versions/{case.reference.id}/original").status_code == 403
    assert case.publish()["revision"] == 1
    for key, status in (("organization_id", 403), ("project_id", 403), ("profile_id", 404)):
        denied = case.client.post(case.url, json={**case.payload, key: str(uuid4())})
        assert denied.status_code == status and str(case.reference.id) not in denied.text
        assert case.sessions.schema not in denied.text
    case.app.dependency_overrides[verified_identity] = lambda: replace(case.reader, organization_id=uuid4())
    assert case.client.post(case.url, json=case.payload).status_code == 403
    case.app.dependency_overrides[verified_identity] = lambda: case.reader
    pin = case.select_document(case.subject)
    for substituted, status in (
        ({**pin, "version_id": str(uuid4())}, 403),
        ({**pin, "version_id": str(case.reference.id)}, 422),
    ):
        response = case.client.post(case.url, json={**case.payload, "documents": [substituted]})
        assert response.status_code == status
    assert case.client.post(case.url, json={**case.payload, "profile_revision": 2}).status_code == 409
    successful = case.client.post(case.url, json=case.payload)
    assert successful.status_code == 201
    report = successful.json()
    assert report["status"] == "match" and report["complete"]
    result, = report["results"]
    actual, = result["subject_evidence"]
    assert actual["pin"]["source_hash"] == case.subject.sha256
    assert actual["normalized"]["interval"]["low"] == "24"
    assert actual["citations"][0]["text"] == "Measured voltage: 24000 mV"
    assert actual["citations"][0]["anchor"]["source_id"]
    assert len(result["reference_evidence"]) == 2
    url = f"{case.url}/{report['run_id']}"
    assert case.client.get(url).json() == report
    repeated = case.client.post(case.url, json=case.payload).json()
    assert repeated.pop("run_id") != report.pop("run_id")
    assert repeated == report
    for line, status in (("Measured voltage: 30 V", "mismatch"), ("Other field: —", "unknown")):
        subject = case.register(line)
        response = case.client.post(case.url, json={**case.payload, "documents": [case.select_document(subject)]})
        assert response.status_code == 201 and response.json()["status"] == status
    case.app.dependency_overrides[verified_identity] = lambda: replace(case.reader, subject="unrelated-reader")
    assert case.client.get(url).status_code == 404
    assert case.client.post(case.url, json=case.payload).status_code == 403
    case.app.dependency_overrides[verified_identity] = lambda: case.reader
    case.revoke()
    assert case.client.get(url).status_code == 409
    assert case.client.post(case.url, json=case.payload).status_code == 404


@pytest.mark.postgres_security
@pytest.mark.parametrize("stage", ["after_profile", "after_rules", "republish", "before_delivery"])
def test_security_committed_policy_change_during_run(security_packet, monkeypatch, stage):
    case = security_packet
    case.publish()
    case.app.dependency_overrides[verified_identity] = lambda: case.reader
    target, name = (validation, "load_manifest") if stage == "after_profile" else (
        (validation, "evaluate_program") if stage in {"after_rules", "republish"} else (validation.ValidationService, "_recheck")
    )
    original = getattr(target, name)
    changed = False

    def checkpoint(*args, **kwargs):
        nonlocal changed
        if stage == "before_delivery":
            case.revoke()
        result = original(*args, **kwargs)
        if stage == "after_profile" and not changed:
            candidate = upload(case.registry, SimpleNamespace(id=case.reference.document_id), "r2",
                               paragraphs("Expected voltage: at most 25 V"))
            case.registry.approve(candidate.id, case.reference.id, ACTOR)
        elif stage == "after_rules":
            case.revoke()
        elif stage == "republish":
            case.republish()
        changed = True
        return result

    monkeypatch.setattr(target, name, checkpoint)
    response = case.client.post(case.url, json=case.payload)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "comparison_reference_snapshot_changed"


@pytest.mark.postgres_security
def test_security_original_corruption_invalidates_saved_report(security_packet):
    case = security_packet
    case.publish()
    case.app.dependency_overrides[verified_identity] = lambda: case.reader
    first = case.client.post(case.url, json=case.payload)
    assert first.status_code == 201 and first.json()["status"] == "match"
    url = f"{case.url}/{first.json()['run_id']}"
    path = case.storage.root / case.subject.storage_key
    original = path.read_bytes()
    path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
    for result in (case.client.get(url), case.client.post(case.url, json=case.payload)):
        assert result.status_code == 409 and result.json()["detail"]["code"] == "validation_original_invalid"
        assert str(path) not in result.text


@pytest.mark.postgres_security
@pytest.mark.parametrize("failure", ["timeout", "disconnect", "invalid_catalog"])
def test_security_database_failures_are_safe(security_packet, failure):
    case = security_packet
    case.publish()
    case.app.dependency_overrides[verified_identity] = lambda: case.reader
    if failure == "invalid_catalog":
        with case.sessions.migrator.begin() as session:
            session.execute(text("""
                UPDATE reference_comparison_items SET specification = CAST(:spec AS jsonb) WHERE requirement_id = :id
            """), {"spec": "[]", "id": case.requirement.requirement_id})

    def fault(conn, cursor, statement, parameters, *_):
        if "reference_read_comparison_manifest(" in statement:
            if failure == "timeout":
                cursor.execute("SET LOCAL statement_timeout = '10ms'")
                return "SELECT pg_sleep(0.2)", ()
            if failure == "disconnect":
                conn.connection.driver_connection.close()
        return statement, parameters

    event.listen(case.engine, "before_cursor_execute", fault, retval=True)
    try:
        response = case.client.post(case.url, json=case.payload)
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == (
            "comparison_manifest_invalid" if failure == "invalid_catalog" else "validation_database_failed"
        )
        assert case.sessions.schema not in response.text and "SELECT" not in response.text
    finally:
        event.remove(case.engine, "before_cursor_execute", fault)


@pytest.fixture
def durable_packet(security_packet):
    case = security_packet
    settings = case.app.state.settings
    case.baseline = case.app.state.validation_service
    case.store = PostgresValidationRunStore(case.engine, case.storage, settings.validation_report_retention_days)
    case.app.state.validation_service = validation.ValidationService(case.engine, case.storage, settings,
                                                                    report_store=case.store)
    case.app.dependency_overrides[verified_identity] = lambda: case.reader
    case.publish()
    return case


@pytest.mark.postgres_security
@pytest.mark.parametrize("event_name", ["revoke", "republish", "original"])
def test_security_durable_report_restart_and_source_changes(durable_packet, event_name):
    case = durable_packet
    first = case.client.post(case.url, json=case.payload)
    assert first.status_code == 201, first.text
    report = first.json()
    report_url = f"{case.url}/{report['run_id']}"
    # Dispose the pool and rebuild both application-facing service and report store.
    case.engine.dispose()
    settings = case.app.state.settings
    reopened = PostgresValidationRunStore(case.engine, case.storage, settings.validation_report_retention_days)
    case.app.state.validation_service = validation.ValidationService(case.engine, case.storage, settings,
                                                                    report_store=reopened)
    assert case.client.get(report_url).json() == report
    for outsider in (replace(case.reader, organization_id=uuid4()), replace(case.reader, subject="unrelated-reader")):
        case.app.dependency_overrides[verified_identity] = lambda: outsider
        assert case.client.get(report_url).status_code == 404
    case.app.dependency_overrides[verified_identity] = lambda: case.reader
    if event_name == "original":
        path = case.storage.root / case.subject.storage_key
        body = path.read_bytes()
        path.write_bytes(bytes([body[0] ^ 1]) + body[1:])
    else:
        getattr(case, event_name)()
    rejected = case.client.get(report_url)
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == (
        "validation_original_invalid" if event_name == "original" else "comparison_reference_snapshot_changed"
    )


def _read_validation_in_fresh_process(channel, stamp, run, storage_root, reader, run_id):
    try:
        target = parse_target(os.getenv("C1_TEST_DATABASE_URL"), os.getenv("C1_RUNTIME_TEST_DATABASE_URL"),
                              os.getenv("C1_TEST_SYSTEM_IDENTIFIER"))
        with_engine = create_engine(target.runtime, connect_args=connection_options(run.schema), hide_parameters=True)
        admin = create_engine(target.admin, connect_args=connection_options(), hide_parameters=True)
        try:
            bind_engine(with_engine, admin, target, stamp, "c1_runtime", "c1_runtime", run)
            settings = Settings(_env_file=None, reference_database_url="")
            storage = LocalOriginalStorage(storage_root)
            store = PostgresValidationRunStore(with_engine, storage, settings.validation_report_retention_days)
            service = validation.ValidationService(with_engine, storage, settings, report_store=store)
            channel.send(("report", json.loads(service.get(reader, run_id))))
        finally:
            with_engine.dispose()
            admin.dispose()
    except Exception as error:
        channel.send(("error", type(error).__name__))
    finally:
        channel.close()


@pytest.mark.postgres_security
def test_security_durable_report_is_readable_in_a_new_process(durable_packet):
    case = durable_packet
    response = case.client.post(case.url, json=case.payload)
    assert response.status_code == 201
    report = response.json()
    ctx = get_context("spawn")
    receive, send = ctx.Pipe(duplex=False)
    worker = ctx.Process(target=_read_validation_in_fresh_process,
                         args=(send, case.sessions.stamp, case.sessions.run, case.storage.root, case.reader,
                               UUID(report["run_id"])))
    worker.start()
    send.close()
    try:
        assert receive.poll(30), "Fresh report reader did not finish"
        assert receive.recv() == ("report", report)
        worker.join(timeout=10)
        assert worker.exitcode == 0
    finally:
        receive.close()
        if worker.is_alive():
            worker.terminate()
            worker.join(timeout=10)
        worker.close()


@pytest.mark.postgres_security
def test_security_durable_finalization_checks_publication_in_transaction(durable_packet, monkeypatch):
    case = durable_packet
    check = validation._current_snapshot
    begin = case.store.begin
    complete = case.store._complete
    runs = []
    checked = []

    def remember(run_id, *args):
        begin(run_id, *args)
        runs.append(run_id)

    def revoke_before_transaction(*args):
        # Reading the job row already establishes the REPEATABLE READ snapshot.
        case.revoke()
        return complete(*args)

    def check_in_transaction(conn, actor, data):
        assert isinstance(conn, Connection)
        assert conn.in_transaction() and conn.get_isolation_level() == "REPEATABLE READ"
        checked.append(conn)
        return check(conn, actor, data)

    monkeypatch.setattr(case.store, "begin", remember)
    monkeypatch.setattr(case.store, "_complete", revoke_before_transaction)
    monkeypatch.setattr(validation, "_current_snapshot", check_in_transaction)
    response = case.client.post(case.url, json=case.payload)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "comparison_reference_snapshot_changed"
    assert len(checked) == 1
    with case.sessions.migrator.begin() as session:
        assert session.execute(text("SELECT status, report FROM validation_runs WHERE run_id = :run"),
                               {"run": runs[0]}).one() == ("failed", None)


@pytest.mark.postgres_security
def test_security_durable_attempts_race_and_expire(durable_packet):
    case = durable_packet
    data = validation.ValidationRequest.model_validate(case.payload)
    snapshot = validation._load_snapshot(case.engine, case.reader, data)
    run_id, abandoned = uuid4(), uuid4()
    case.store.begin(run_id, case.reader, data, snapshot)
    case.store.begin(abandoned, case.reader, data, snapshot)
    assert case.client.get(f"{case.url}/{abandoned}").status_code == 404
    report = validation._evaluate(snapshot, data, case.storage, case.app.state.settings, run_id)
    ready = Barrier(2, timeout=10)

    def finish():
        ready.wait()
        return validation.ValidationReport.model_validate_json(
            case.store.complete(run_id, case.reader, data, snapshot, report)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(finish) for _ in range(2)]
        assert [attempt.result(timeout=30) for attempt in attempts] == [report, report]

    with case.engine.begin() as conn:
        assert conn.scalar(text("SELECT current_user")) == "c1_runtime"
        assert not conn.scalar(text("SELECT has_table_privilege('validation_runs', 'SELECT')"))
        assert not conn.scalar(text("SELECT has_table_privilege('validation_runs', 'UPDATE')"))
        assert not conn.scalar(text("SELECT has_function_privilege('validation_run_cleanup(integer)', 'EXECUTE')"))
    with case.sessions.migrator.begin() as session:
        assert session.scalar(text("SELECT count(*) FROM validation_runs WHERE run_id = :run AND status = 'completed'"),
                              {"run": run_id}) == 1
        days = case.app.state.settings.validation_report_retention_days
        assert session.scalar(text("""
            SELECT retain_until = started_at + make_interval(days => :days) FROM validation_runs WHERE run_id = :run
        """), {"run": run_id, "days": days})
        session.execute(text("""
            UPDATE validation_runs SET started_at = now() - interval '2 hours',
                finished_at = CASE WHEN status = 'completed' THEN now() - interval '901 seconds' END
            WHERE run_id IN (:run, :abandoned)
        """), {"run": run_id, "abandoned": abandoned})
    assert case.client.get(f"{case.url}/{run_id}").status_code == 404
    with case.sessions.migrator.begin() as session:
        session.execute(text("UPDATE validation_runs SET retain_until = now() - interval '1 minute' WHERE run_id = :run"),
                        {"run": run_id})
        maintainer = session.connection().engine
    assert cleanup_validation_runs(maintainer, 1) == (0, 1)
    assert cleanup_validation_runs(maintainer, 1) == (1, 0)
    with case.sessions.migrator.begin() as session:
        assert session.scalar(text("SELECT count(*) FROM validation_runs WHERE run_id = :run"), {"run": run_id}) == 0
        state = session.execute(text("""
            SELECT status, error_code, report FROM validation_runs WHERE run_id = :run
        """), {"run": abandoned}).one()
        assert state == ("failed", "validation_interrupted", None)


@pytest.mark.postgres_security
def test_security_durable_report_database_failure(durable_packet):
    case = durable_packet
    created = case.client.post(case.url, json=case.payload)
    assert created.status_code == 201

    def disconnect(conn, cursor, statement, *_):
        if ".validation_run_read(" in statement:
            conn.connection.driver_connection.close()

    event.listen(case.engine, "before_cursor_execute", disconnect)
    try:
        response = case.client.get(f"{case.url}/{created.json()['run_id']}")
        assert response.status_code == 503
        assert response.json()["detail"]["code"] == "validation_database_failed"
        assert created.json()["run_id"] not in response.text
    finally:
        event.remove(case.engine, "before_cursor_execute", disconnect)


@pytest.mark.postgres_security
def test_security_durable_report_matches_baseline_and_measures_sql(durable_packet, record_property):
    case = durable_packet
    inputs = [validation.ValidationRequest.model_validate(case.payload)]
    for line in ("Measured voltage: 30 V", "Other field: —"):
        sample = case.register(line)
        inputs.append(validation.ValidationRequest.model_validate(
            {**case.payload, "documents": [case.select_document(sample)]}
        ))
    active_sql = []

    def before(conn, cursor, statement, *_):
        conn.info["validation_measure_start"] = perf_counter()

    def after(conn, cursor, statement, *_):
        active_sql.append((perf_counter() - conn.info.pop("validation_measure_start")) * 1000)

    measurements = {"baseline": [], "postgres": []}
    services = {"baseline": case.baseline, "postgres": case.app.state.validation_service}
    event.listen(case.engine, "before_cursor_execute", before)
    event.listen(case.engine, "after_cursor_execute", after)
    try:
        for repeat in range(12):
            reports = {}
            order = tuple(services) if repeat % 2 == 0 else tuple(reversed(services))
            for mode in order:
                active_sql.clear()
                before_run = perf_counter()
                body = services[mode].start(case.reader, inputs[(repeat // 2) % len(inputs)])
                measurements[mode].append(((perf_counter() - before_run) * 1000, sum(active_sql), len(body)))
                report = json.loads(body)
                del report["run_id"]
                reports[mode] = report
            assert reports["baseline"] == reports["postgres"]
    finally:
        event.remove(case.engine, "before_cursor_execute", before)
        event.remove(case.engine, "after_cursor_execute", after)
    summary = {}
    for mode, samples in measurements.items():
        wall, sql, sizes = zip(*samples)
        summary[mode] = {
            "n": len(wall), "report_bytes": max(sizes),
            "wall_p50_ms": rag_eval.percentile(wall, .5), "wall_p95_ms": rag_eval.percentile(wall, .95),
            "sql_p50_ms": rag_eval.percentile(sql, .5), "sql_p95_ms": rag_eval.percentile(sql, .95),
        }
    summary["paired"] = {}
    for index, key in enumerate(("wall_ms", "sql_ms")):
        delta = [p[index] - b[index] for p, b in zip(measurements["postgres"], measurements["baseline"], strict=True)]
        summary["paired"][key] = {"p50": rag_eval.percentile(delta, .5), "p95": rag_eval.percentile(delta, .95)}
    record_property("c331_persistence_metrics", json.dumps(summary))
    print(json.dumps(summary))


def test_manifest_rejects_ineligible_versions_and_unassigned_operator(admission, registry, sessions):
    case = admission
    entry = Requirement(uuid4(), "Voltage", "Required voltage", "numeric", frozenset({case.item.id}))
    publish = partial(publish_manifest, case.writer, case.criteria, schema=sessions.schema)
    case.replace(case.item.id, case.policy, allowed_subjects=(case.reader.subject,), expected_revision=None)
    with pytest.raises(DocumentError) as draft:
        publish((entry,), expected_revision=None)
    assert draft.value.code == "comparison_manifest_ineligible_version"
    registry.approve(case.item.id, None, ACTOR)
    with pytest.raises(DocumentError) as unauthorized:
        publish_manifest(case.writer, replace(case.criteria, project_id=uuid4()), (entry,),
                         expected_revision=None, schema=sessions.schema)
    assert unauthorized.value.status_code == 403
    with pytest.raises(DocumentError) as empty:
        publish((), expected_revision=None)
    assert empty.value.status_code == 422
    assert publish((entry,), expected_revision=None) == 1
    case.replace(case.item.id, case.policy, allowed_subjects=(), expected_revision=1)
    with pytest.raises(DocumentError) as revoked:
        publish((entry,), expected_revision=1)
    assert revoked.value.code == "comparison_manifest_ineligible_version"
    assert load_manifest(case.engine, case.criteria, case.reader) is None
    with sessions.migrator() as session:
        assert session.scalar(text("SELECT active_revision FROM reference_comparison_manifests WHERE project_id = :id"),
                              {"id": case.criteria.project_id}) == 1
    registry.archive(case.item.id, ACTOR)
    with pytest.raises(DocumentError) as archived:
        publish((entry,), expected_revision=1)
    assert archived.value.code == "comparison_manifest_ineligible_version"


@pytest.mark.parametrize("sql", [
    "SELECT * FROM reference_comparison_items",
    "UPDATE reference_comparison_manifests SET active_revision = NULL",
    "DELETE FROM reference_comparison_revisions",
    "SELECT reference_publish_manifest(NULL, NULL, NULL, NULL, NULL)",
])
def test_runtime_cannot_publish_or_change_manifest(sessions, sql):
    with pytest.raises(DBAPIError) as rejected, sessions.engine.begin() as conn:
        conn.execute(text(sql))
    assert rejected.value.orig.sqlstate == "42501"


@pytest.mark.parametrize("sql", [
    "INSERT INTO reference_retrieval_acl(version_id, subject) VALUES (NULL, 'forged')",
    "DELETE FROM reference_retrieval_acl",
    "UPDATE reference_retrieval_policy SET policy_revision = 1",
    "TRUNCATE reference_retrieval_acl",
])
def test_runtime_cannot_change_retrieval_policy_or_acl(sessions, sql):
    with pytest.raises(DBAPIError) as denied, sessions.engine.begin() as conn:
        conn.exec_driver_sql(sql)
    assert denied.value.orig.sqlstate == "42501"


def test_policy_operator_cannot_claim_unassigned_documents_or_write_outside_project(admission, registry, valid_docx, sessions):
    case = admission
    unassigned = upload(registry, create_document(registry), "r1", valid_docx)
    with pytest.raises(DocumentError) as unbound:
        case.replace(unassigned.id, case.policy, allowed_subjects=(), expected_revision=None)
    assert unbound.value.status_code == 403

    other_project = uuid4()
    with sessions.migrator.begin() as session:
        session.execute(text("INSERT INTO reference_policy_projects VALUES (:document_id, :project)"),
                        {"document_id": unassigned.document_id, "project": other_project})
    with pytest.raises(DocumentError) as forbidden:
        case.replace(unassigned.id, replace(case.policy, project_id=other_project),
                     allowed_subjects=(), expected_revision=None)
    assert forbidden.value.status_code == 403

    with sessions.migrator.begin() as session:
        session.execute(text("DELETE FROM reference_policy_operators WHERE project_id = :project"),
                        {"project": case.policy.project_id})
    with pytest.raises(DocumentError) as revoked:
        case.replace(case.item.id, case.policy, allowed_subjects=(), expected_revision=None)
    assert revoked.value.status_code == 403


def test_policy_function_is_not_callable_by_runtime_and_operator_has_no_direct_writes(admission, sessions):
    case = admission
    with pytest.raises(DocumentError) as forbidden:
        replace_policy(case.engine, case.item.id, case.policy, allowed_subjects=(), expected_revision=None,
                       schema=sessions.schema)
    assert forbidden.value.status_code == 403
    with case.engine.connect() as conn:
        assert not conn.scalar(text("SELECT has_function_privilege('public', :function, 'EXECUTE')"),
                               {"function": f"{sessions.schema}.{POLICY_WRITE_FUNCTION}"})
    with case.writer.connect() as conn:
        assert conn.scalar(text("SELECT session_user")) == sessions.operator
    schema = sessions.schema
    for sql in (
        f"DELETE FROM {schema}.reference_retrieval_acl",
        f"UPDATE {schema}.reference_retrieval_policy SET policy_revision = 1",
        f"DELETE FROM {schema}.reference_policy_operators",
        f"UPDATE {schema}.reference_policy_projects SET project_id = gen_random_uuid()",
    ):
        with pytest.raises(DBAPIError) as denied, case.writer.begin() as conn:
            conn.exec_driver_sql(sql)
        assert denied.value.orig.sqlstate == "42501"


def test_indexer_reads_only_project_eligible_versions_and_revalidates_acl(admission, registry, sessions, valid_docx,
                                                                        index_services):
    case = admission
    project = case.policy.project_id
    other_project = uuid4()
    registry.approve(case.item.id, None, ACTOR)
    case.replace(case.item.id, case.policy, allowed_subjects=(case.reader.subject,), expected_revision=None)

    for reason in ("draft", "archived", "no_policy", "no_acl", "expired", "unpublished", "other_project"):
        doc = create_document(registry)
        item = upload(registry, doc, "r1", valid_docx)
        if reason != "draft":
            registry.approve(item.id, None, ACTOR)
        policy = replace(case.policy, project_id=other_project) if reason == "other_project" else case.policy
        if reason == "expired":
            policy = replace(policy, valid_until=datetime(2001, 1, 1, tzinfo=timezone.utc))
        if reason == "unpublished":
            policy = replace(policy, published=False)
        authorize_operator(sessions, policy.project_id, doc.id)
        if reason != "no_policy":
            readers = () if reason == "no_acl" else (case.reader.subject,)
            case.replace(item.id, policy, allowed_subjects=readers, expected_revision=None)
        if reason == "archived":
            registry.archive(item.id, ACTOR)

    def run():
        return reconcile_project(case.engine, registry.storage, registry.settings,
                                 index_services.qdrant, project, index_services.embedder)

    first = run()
    points = index_services.collections[first.collection]["points"]
    assert {point["payload"]["version_id"] for point in points.values()} == {str(case.item.id)}

    case.replace(case.item.id, case.policy, allowed_subjects=("replacement",), expected_revision=1)
    assert check_eligible_versions(case.engine, case.reader, case.criteria, (VersionRevision(case.item.id, 1),)) == ()

    def revoke_during_upload():
        case.replace(case.item.id, case.policy, allowed_subjects=(), expected_revision=2)

    index_services.upload = revoke_during_upload
    with pytest.raises(IndexingError, match="eligibility changed"):
        run()
    assert list(index_services.aliases.values()) == [first.collection]
    index_services.upload = None
    assert run().points == 0


def test_postgres_advisory_lock_blocks_a_second_publisher(admission, registry, index_services):
    case = admission
    project = case.policy.project_id
    alias = f"reference_chunks_{project.hex}_active"
    key = int.from_bytes(sha256_hash(alias.encode()).digest()[:8], signed=True)
    with case.engine.begin() as conn:
        conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        with pytest.raises(IndexingError, match="Another process"):
            reconcile_project(case.engine, registry.storage, registry.settings,
                              index_services.qdrant, project, index_services.embedder)
    assert not index_services.aliases


@pytest.mark.parametrize("change", ["archive", "acl"])
def test_search_revalidates_postgres_after_candidates_and_originals(change, admission, registry, index_services,
                                                            monkeypatch):
    case = admission
    registry.approve(case.item.id, None, ACTOR)
    case.replace(case.item.id, case.policy, allowed_subjects=(case.reader.subject,), expected_revision=None)
    project = case.policy.project_id
    qdrant, embedder = index_services.qdrant, index_services.embedder
    published = reconcile_project(case.engine, registry.storage, registry.settings, qdrant, project, embedder)

    def run():
        return search.search_references(case.engine, registry.storage, registry.settings, qdrant, embedder,
                                        case.reader, case.criteria, "документ", mode="dense_only")

    assert run().hits
    load = search._source_chunks

    def load_then_revoke(*args):
        hits = load(*args)
        assert hits
        if change == "archive":
            registry.archive(case.item.id, ACTOR)
        else:
            case.replace(case.item.id, case.policy, allowed_subjects=("another-reader",), expected_revision=1)
        return hits

    monkeypatch.setattr(search, "_source_chunks", load_then_revoke)
    with pytest.raises(DocumentError) as stale:
        run()
    assert stale.value.code == "reference_search_snapshot_changed"
    assert qdrant.active_collection(f"reference_chunks_{project.hex}_active") == published.collection


def test_ollama_hybrid_end_to_end(sessions, registry, ollama_embedding_settings):
    settings = ollama_embedding_settings
    if not settings.reference_qdrant_url:
        pytest.skip("Set REFERENCE_QDRANT_TEST_URL for isolated end-to-end testing.")
    key = settings.reference_qdrant_api_key.get_secret_value()
    project = uuid4()
    published_policy = PublicationPolicy(project, "contract", "controller", datetime(2000, 1, 1, tzinfo=timezone.utc),
                                         published=True)
    versions = []
    for sample in CASES:
        document = registry.create_document(DocumentCreate(title=sample.title, document_type="Specification"))
        version = upload(registry, document, "r1", sample.docx())
        registry.approve(version.id, None, ACTOR)
        authorize_operator(sessions, project, document.id)
        replace_policy(sessions.writer, version.id, published_policy, allowed_subjects=(ACTOR.subject,),
                       expected_revision=None, schema=sessions.schema)
        versions.append(version)
    with (
        httpx.Client(base_url=service_url(settings.reference_qdrant_url), headers={"api-key": key} if key else {},
                     timeout=30, trust_env=False) as qdrant_http,
        httpx.Client(base_url=service_url(settings.reference_embedding_url), timeout=90, trust_env=False) as ollama_http,
    ):
        adapter = Qdrant(qdrant_http)
        adapter.verify_version()
        embedder = configured_embeddings(ollama_http, settings)
        result = reconcile_project(sessions.engine, registry.storage, settings, adapter, project, embedder)
        assert result.changed and result.points == 2 * len(CASES)
        assert not reconcile_project(sessions.engine, registry.storage, settings, adapter, project, embedder).changed

    app = create_app(settings)
    app.include_router(retrieval_router)
    app.state.reference_registry = registry
    app.state.reference_primary = sessions.engine
    body = {"project_id": str(project), "authority": "contract", "scope": "controller", "top_k": 3}
    expected = str(versions[0].id)
    with TestClient(app) as client:
        denied = client.post("/reference-search", json={**body, "query": CASES[0].exact_query},
                             headers={"X-User-ID": ACTOR.subject})
        assert denied.status_code == 401
        app.dependency_overrides[verified_identity] = lambda: ACTOR
        for mode, query in (
            ("bm25_only", CASES[0].exact_query),
            ("dense_only", CASES[0].semantic_query),
            ("hybrid_rrf", CASES[0].exact_query + " " + CASES[0].semantic_query),
        ):
            response = client.post("/reference-search", json={**body, "query": query, "mode": mode})
            assert response.status_code == 200, response.json()
            payload = response.json()
            assert payload["collection"] == result.collection
            assert payload["hits"][0]["chunk"]["version_id"] == expected
            assert all(hit["chunk"]["anchor"]["source_id"].startswith("word/document.xml:") for hit in payload["hits"])
            print(f"{mode}: first source={payload['hits'][0]['chunk']['text']}")
        registry.archive(versions[0].id, ACTOR)
        response = client.post("/reference-search", json={**body, "query": CASES[0].exact_query, "mode": "bm25_only"})
        assert response.status_code == 200
        assert all(hit["chunk"]["version_id"] != expected for hit in response.json()["hits"])


def test_reference_rag_evaluation(sessions, registry, ollama_embedding_settings, monkeypatch):
    destination = os.getenv("REFERENCE_RAG_EVALUATION_OUTPUT")
    rank_destination = os.getenv("REFERENCE_RAG_BRANCH_CAPTURE_OUTPUT")
    settings = ollama_embedding_settings
    if not (destination or rank_destination) or not settings.reference_qdrant_url:
        pytest.skip("Configure a retrieval evaluation output and REFERENCE_QDRANT_TEST_URL.")
    corpus_data, dataset_digest = rag_eval.dataset()
    project = rag_eval.fixture_id("project", "primary")
    foreign = rag_eval.fixture_id("project", "foreign")
    policy = PublicationPolicy(project, "contract", "technical", datetime(2000, 1, 1, tzinfo=timezone.utc),
                               published=True)
    sources, documents = {}, {}
    for spec in corpus_data["documents"]:
        key, state = spec["key"], spec.get("state", "eligible")
        family = spec.get("family", key)
        document_id, version_id = rag_eval.fixture_id("document", family), rag_eval.fixture_id("version", key)
        project_id = foreign if state == "foreign" else project
        data = rag_eval.make_docx(spec["text"])
        validate_docx(data, registry.settings)
        digest = sha256(data)
        with registry.sessions.begin() as session:
            if family not in documents:
                session.add(ReferenceDocument(id=document_id, title=family, document_type="Synthetic"))
                session.flush()
            session.add(DocumentVersion(
                id=version_id, document_id=document_id, version_number=spec.get("revision", "r1"),
                sha256=digest, storage_key=registry.storage.put(data, digest),
                original_filename=f"{key}.docx", size_bytes=len(data),
            ))
        if family not in documents:
            authorize_operator(sessions, project_id, document_id)
        chunk_id = None
        if state != "draft":
            version = registry.approve(version_id, documents.get(family), ACTOR)
            chunk, = build_chunks(version, registry.storage, registry.settings)
            assert chunk.text == spec["text"]
            chunk_id = str(chunk.chunk_id)
        documents[family] = version_id
        readers = {"restricted": ("fixture-lab",), "foreign": ("fixture-foreign",)}.get(state, (ACTOR.subject,))
        replace_policy(sessions.writer, version_id, replace(policy, project_id=project_id),
                       allowed_subjects=readers, expected_revision=None, schema=sessions.schema)
        sources[key] = {**spec, "state": state, "project_id": str(project_id), "readers": list(readers),
                        "document_id": str(document_id), "version_id": str(version_id), "chunk_id": chunk_id}

    queries = []
    for query in corpus_data["queries"]:
        assert all(sources[key]["state"] == "eligible" for key in query["grades"])
        queries.append({
            **query, "project_id": str(project), "subject": ACTOR.subject, "authority": policy.authority,
            "scope": policy.scope, "judgments": [
                {"version_id": sources[key]["version_id"], "chunk_id": sources[key]["chunk_id"], "grade": grade}
                for key, grade in query["grades"].items()
            ],
        })

    qdrant_key = settings.reference_qdrant_api_key.get_secret_value()
    with (
        httpx.Client(base_url=service_url(settings.reference_qdrant_url),
                     headers={"api-key": qdrant_key} if qdrant_key else {}, timeout=30, trust_env=False) as qdrant_http,
        httpx.Client(base_url=service_url(settings.reference_embedding_url), timeout=90, trust_env=False) as ollama_http,
    ):
        qdrant = Qdrant(qdrant_http)
        qdrant_version = qdrant_http.get("").raise_for_status().json()["version"]
        assert qdrant_version == "1.18.3"
        embedder = configured_embeddings(ollama_http, settings)
        publisher = partial(reconcile_project, sessions.engine, registry.storage, settings, qdrant, embedder=embedder)
        main_index = publisher(project)
        foreign_index = publisher(foreign)
        published_ids = qdrant.point_ids(main_index.collection)
        assert published_ids == {source["chunk_id"] for source in sources.values()
                                 if source["state"] in {"eligible", "stale", "restricted"}}
        assert foreign_index.points == 1
        manifest = qdrant.metadata(main_index.collection)
        ollama_version = ollama_http.get("api/version").raise_for_status().json()["version"]

    # Keep the archived bulletin in the physical collection as a deliberate stale candidate.
    registry.archive(rag_eval.fixture_id("version", "stale"), ACTOR)
    app = create_app(settings)
    app.include_router(retrieval_router)
    app.state.reference_registry = registry
    app.state.reference_primary = sessions.engine
    request = {"project_id": str(project), "authority": policy.authority, "scope": policy.scope}
    pairs = {(source["version_id"], source["chunk_id"]): source for source in sources.values() if source["chunk_id"]}
    with TestClient(app) as client:
        assert client.post("/reference-search", json={**request, "query": "IP67"},
                           headers={"X-User-ID": ACTOR.subject}).status_code == 401
        app.dependency_overrides[verified_identity] = lambda: ACTOR
        denied_project = client.post("/reference-search", json={**request, "project_id": str(foreign), "query": "IP67"})
        app.dependency_overrides[verified_identity] = lambda: Identity("fixture-no-acl", may_read_references=True)
        denied_acl = client.post("/reference-search", json={**request, "query": "IP67"})
        app.dependency_overrides[verified_identity] = lambda: ACTOR
        assert denied_project.status_code == denied_acl.status_code == 403
        if rank_destination:
            branch_results = []
            fuse = search._fuse

            def capture(branches, k, weights):
                branch_results.append([
                    [{"chunk_id": str(pid), "version_id": str(version.version_id), "score": score}
                     for pid, version, score in branch]
                    for branch in branches
                ])
                return fuse(branches, k, weights)

            with monkeypatch.context() as patch:
                patch.setattr(search, "_fuse", capture)
                observations = rag_eval.measure(client, request, queries, pairs, modes=("hybrid_rrf",), repeats=1,
                                                warmup=False)
            for observation, (lexical, dense) in zip(observations, branch_results, strict=True):
                observation["branches"] = {"bm25": lexical, "dense": dense}
        else:
            observations = rag_eval.measure(client, request, queries, pairs)

    evidence = {
        "dataset_sha256": dataset_digest, "project_id": str(project), "qdrant_version": qdrant_version,
        "ollama_version": ollama_version, "manifest": manifest, "rrf_k": settings.reference_rrf_k,
        "top_k": rag_eval.TOP_K, "repeats": rag_eval.REPEATS, "sources": list(sources.values()),
        "queries": queries, "observations": observations,
        "safety": {"forged_identity": 401, "foreign_project": 403, "identity_without_acl": 403,
                   "forbidden_hits": 0, "stale_and_restricted_points_in_active_index": True},
    }
    if rank_destination:
        evidence["repeats"] = 1
        evidence["weights"] = [str(settings.reference_rrf_bm25_weight), str(settings.reference_rrf_dense_weight)]
    path = Path(rank_destination or destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not rank_destination:
        print(json.dumps(rag_eval.summarize(evidence)["groups"]["all"], ensure_ascii=True))


def _comparison_upload(registry, fixture, document, revision):
    results = []

    def extract(data, settings, provider, *, parser, **options):
        assert parser == "docling" and data == fixture.data
        sources = load_sources(data, settings, "ooxml")[0]
        refs = {source_ref(source): source.id for source in sources if source.citable}
        result = run_extraction(data, settings, provider, parser="ooxml",
                                transport=mock_transport(fixture, source_refs=refs), **options)
        results.append(result)
        return result

    started = perf_counter()
    item = upload(registry, document, revision, fixture.data)
    uploaded = perf_counter()
    initial = registry.extractor
    try:
        registry.extractor = extract
        snapshot = registry.extract(item.id, ExtractionRequest(request_id=uuid4()))
    finally:
        registry.extractor = initial
    elapsed = {"upload": (uploaded - started) * 1000, "b1": (perf_counter() - uploaded) * 1000}
    result, = results
    assert result.document_sha256 == item.sha256 == sha256(fixture.data)
    assert snapshot.status == "completed" and not result.issues
    assert len(snapshot.parameters) == len(result.fields) == len(fixture.gold)
    assert all(field.status == "verified" and field.quote_origin == "source_ref_verified" for field in result.fields)
    for parameter, field in zip(snapshot.parameters, result.fields, strict=True):
        evidence = parameter.evidence
        assert (evidence.source_id, evidence.quote, evidence.quote_start, evidence.quote_end) == (
            field.source_id, field.quote, field.quote_start, field.quote_end,
        )
    return item, result, snapshot.id, elapsed


def _comparison_evidence(claim, data, settings):
    sources = {source.id: source for source in load_sources(data, settings, "ooxml")[0]}
    for citation in (claim.citation, claim.label):
        if citation is not None:
            anchor = citation.anchor
            source = sources[anchor.source_id]
            assert anchor.source_id.startswith("word/document.xml:")
            assert source.text[anchor.start:anchor.end] == citation.text


def test_comparison_evaluation(sessions, registry, ollama_embedding_settings, monkeypatch):
    destination = os.getenv("REFERENCE_COMPARISON_EVALUATION_OUTPUT")
    settings = ollama_embedding_settings
    if not destination or not settings.reference_qdrant_url:
        pytest.skip("Set REFERENCE_COMPARISON_EVALUATION_OUTPUT and REFERENCE_QDRANT_TEST_URL.")
    assert settings.reference_rrf_k == 60
    assert (settings.reference_rrf_bm25_weight, settings.reference_rrf_dense_weight) == (0.5, 0.5)
    project, foreign = uuid4(), uuid4()
    policies = {pid: PublicationPolicy(pid, "contract", "controller", datetime(2000, 1, 1, tzinfo=timezone.utc),
                                       published=True) for pid in (project, foreign)}
    specifications = {}
    approvals = []
    writer = partial(replace_policy, sessions.writer, schema=sessions.schema)
    publisher = partial(publish_manifest, sessions.writer, schema=sessions.schema)
    fixtures = {**compare_eval.REFERENCES, "missing_U03": compare_eval.REFERENCES["annex"],
                "missing_U04": compare_eval.REFERENCES["annex"]}
    for key, fixture in fixtures.items():
        pid = foreign if key == "foreign" else project
        previous = specifications["spec_r1"] if key == "spec_r2" else None
        document = registry.get_document(previous.document_id) if previous else create_document(registry)
        if not previous:
            authorize_operator(sessions, pid, document.id)
        item, _, extraction_id, elapsed = _comparison_upload(registry, fixture, document,
                                                             "r2" if previous else "r1")
        started = perf_counter()
        approved = registry.approve(item.id, previous.id if previous else None, ACTOR)
        elapsed["approval"] = (perf_counter() - started) * 1000
        started = perf_counter()
        writer(item.id, policies[pid], allowed_subjects=("fixture-foreign" if pid == foreign else ACTOR.subject,),
               expected_revision=None)
        elapsed["policy"] = (perf_counter() - started) * 1000
        specifications[key] = approved
        approvals.append({"key": key, "project_id": pid, "document_id": approved.document_id,
                          "version_id": approved.id, "revision": approved.version_number,
                          "source_sha256": approved.sha256, "extraction_id": extraction_id, "ms": elapsed})
    assert registry.get_version(specifications["spec_r1"].id).status == "archived"
    ids = {key: item.document_id for key, item in specifications.items()}
    ms = {}

    def observe(label, elapsed):
        ms[label] = ms.get(label, 0) + elapsed * 1000

    def received(response):
        if response.request.url.path.endswith("/api/embed"):
            response.read()
            observe("embedding_http", perf_counter() - response.request.extensions["comparison_started"])

    def sending(request):
        request.extensions["comparison_started"] = perf_counter()

    def before_sql(_conn, _cursor, _statement, _params, context, _executemany):
        context.comparison_started = perf_counter()

    def after_sql(_conn, _cursor, _statement, _params, context, _executemany):
        observe("postgres_sql", perf_counter() - context.comparison_started)

    with (
        httpx.Client(base_url=service_url(settings.reference_qdrant_url),
                     timeout=30, trust_env=False) as qdrant_http,
        httpx.Client(base_url=service_url(settings.reference_embedding_url), timeout=90, trust_env=False,
                     event_hooks={"request": [sending], "response": [received]}) as ollama_http,
    ):
        qdrant = Qdrant(qdrant_http)
        qdrant_version = qdrant_http.get("").raise_for_status().json()["version"]
        ollama_version = ollama_http.get("api/version").raise_for_status().json()["version"]
        assert qdrant_version == "1.18.3"
        embedder = configured_embeddings(ollama_http, settings)
        assert embedder.version.startswith("nomic-embed-text:latest@sha256:")
        generations = []
        for pid in (project, foreign):
            ms.clear()
            started = perf_counter()
            indexed = reconcile_project(sessions.engine, registry.storage, settings, qdrant, pid, embedder)
            generations.append({**asdict(indexed), "ms": {"total": (perf_counter() - started) * 1000, **ms},
                                "manifest": qdrant.metadata(indexed.collection)})
        active = generations[0]["collection"]
        points_before = qdrant.point_ids(active)
        assert points_before and generations[1]["points"]
        missing_manifest = compare_eval.SCENARIOS[0]
        _, extracted, _, _ = _comparison_upload(registry, missing_manifest.source, create_document(registry), "r1")
        no_catalog, = comparison.compare_document(
            missing_manifest.source.data, extracted,
            (Binding(missing_manifest.name, missing_manifest.name,
                     frozenset(ids[key] for key in missing_manifest.mandatory), missing_manifest.kind),),
            primary=sessions.engine, storage=registry.storage, settings=settings, qdrant=qdrant, embedder=embedder,
            identity=ACTOR, criteria=RetrievalCriteria(project, "contract", "controller"),
        )
        assert (no_catalog.status, no_catalog.reason) == ("unknown", "authoritative_requirements_unavailable")
        assert no_catalog.references == ()

        raw_query = qdrant.query

        def qdrant_query(*args, **kwargs):
            started = perf_counter()
            try:
                return raw_query(*args, **kwargs)
            finally:
                observe("qdrant_query", perf_counter() - started)

        monkeypatch.setattr(qdrant, "query", qdrant_query)
        raw_search = comparison.search_references
        rows = []
        saved = {}
        heads = {}
        event.listen(sessions.engine, "before_cursor_execute", before_sql)
        event.listen(sessions.engine, "after_cursor_execute", after_sql)
        try:
            for case in compare_eval.SCENARIOS:
                pid = foreign if case.situation == "foreign_project" else project
                criteria = RetrievalCriteria(pid, policies[pid].authority, policies[pid].scope)
                requirement = uuid4()
                keys = tuple(f"missing_{case.key}" if key == "missing" else key for key in case.mandatory)
                item_versions = frozenset(specifications[key].id for key in keys)
                entry = Requirement(requirement, case.name, case.name, case.kind, item_versions)
                if case.key == "U08":
                    with pytest.raises(DocumentError) as forbidden:
                        publisher(criteria, (entry,), expected_revision=heads.get(pid))
                    assert forbidden.value.code == "comparison_manifest_ineligible_version"
                    entry = replace(entry, version_ids=frozenset({specifications["spec_r2"].id}))
                revision = heads[pid] = publisher(criteria, (entry,), expected_revision=heads.get(pid))
                if case.key in {"U03", "U04"}:
                    registry.archive(specifications[f"missing_{case.key}"].id, ACTOR)
                ms.clear()
                document = create_document(registry)
                started = perf_counter()
                item, extracted, extraction_id, elapsed = _comparison_upload(registry, case.source, document, "r1")
                mandatory = frozenset(ids[key] for key in keys)
                configured = mandatory
                if case.situation == "incomplete_binding":
                    configured -= {ids["annex"]}
                binding = Binding(case.name, case.name, configured, case.kind)
                options = dict(primary=sessions.engine, storage=registry.storage, settings=settings, qdrant=qdrant,
                               embedder=embedder, identity=ACTOR, criteria=criteria)
                hits, changes = [], []

                def search_then_change(*args, **kwargs):
                    assert kwargs["mode"] == "hybrid_rrf"
                    search_started = perf_counter()
                    result = raw_search(*args, **kwargs)
                    observe("retrieval", perf_counter() - search_started)
                    hits.extend(hit.chunk.version_id for hit in result.hits)
                    if case.situation == "acl_change":
                        target = specifications["current"]
                        assert target.id in hits and not changes
                        writer(target.id, policies[project], allowed_subjects=("fixture-other",), expected_revision=1)
                        changes.append("acl_policy_revision_incremented")
                    if case.situation == "archive":
                        target = specifications["annex"]
                        assert target.id in hits and not changes
                        registry.archive(target.id, ACTOR)
                        changes.append("reference_archived")
                    return result

                decision = None
                comparison_started = perf_counter()
                with monkeypatch.context() as patch:
                    patch.setattr(comparison, "search_references", search_then_change)
                    try:
                        results = comparison.compare_document(case.source.data, extracted, (binding,), **options)
                    except DocumentError as exc:
                        actual, detail = f"error:{exc.status_code}", exc.code
                    else:
                        decision, = results
                        assert decision.requirement_id == requirement and decision.manifest_revision == revision
                        actual, detail = decision.status, decision.reason
                        assert results.complete == (actual != "unknown")
                elapsed["comparison"] = (perf_counter() - comparison_started) * 1000
                total = (perf_counter() - started) * 1000
                rows.append({
                    "key": case.key, "scenario": case.title, "expected": case.expected, "actual": actual, "reason": detail,
                    "input_version_id": item.id, "input_sha256": item.sha256, "input_extraction_id": extraction_id,
                    "input_verified_fields": [field.model_dump() for field in extracted.fields],
                    "mandatory_documents": sorted(mandatory), "bound_documents": sorted(configured),
                    "retrieved_versions": hits, "changes_after_retrieval": changes,
                    "comparison": asdict(decision) if decision else None, "ms": {**elapsed, **ms, "total": total},
                })
                assert specifications["foreign"].id not in hits and specifications["spec_r1"].id not in hits
                if decision:
                    for claim in decision.input_evidence:
                        _comparison_evidence(claim, case.source.data, settings)
                    comparison.revalidate_references(sessions.engine, ACTOR, criteria, decision.references)
                    for reference in decision.references:
                        assert reference.version.document_id in mandatory
                        key = next(key for key, spec in specifications.items() if spec.id == reference.version.version_id)
                        original = fixtures[key].data
                        assert reference.version.source_hash == sha256(original)
                        assert reference.version.revision == specifications[key].version_number
                        _comparison_evidence(reference.claim, original, settings)
                    if actual in {"match", "mismatch", "not_applicable"}:
                        assert decision.rule and {reference.version.document_id for reference in decision.references} == mandatory
                    comparison.revalidate_comparison(sessions.engine, ACTOR, results)
                    saved[case.key] = results
                if case.key == "M04":
                    def replace_after_search(*args, **kwargs):
                        result = raw_search(*args, **kwargs)
                        heads[pid] = publisher(criteria, (entry,), expected_revision=revision)
                        return result

                    with monkeypatch.context() as patch:
                        patch.setattr(comparison, "search_references", replace_after_search)
                        with pytest.raises(DocumentError) as changed:
                            comparison.compare_document(case.source.data, extracted, (), **options)
                    assert changed.value.code == "comparison_reference_snapshot_changed"
                    with pytest.raises(DocumentError) as stale:
                        comparison.revalidate_comparison(sessions.engine, ACTOR, saved[case.key])
                    assert stale.value.code == "comparison_reference_snapshot_changed"
        finally:
            event.remove(sessions.engine, "before_cursor_execute", before_sql)
            event.remove(sessions.engine, "after_cursor_execute", after_sql)
        assert qdrant.point_ids(active) == points_before

    criteria = RetrievalCriteria(project, "contract", "controller")
    for key in ("M03", "M01"):
        with pytest.raises(DocumentError) as changed:
            comparison.revalidate_references(sessions.engine, ACTOR, criteria, saved[key].results[0].references)
        assert changed.value.code == "comparison_reference_snapshot_changed"
        with pytest.raises(DocumentError) as changed:
            comparison.revalidate_comparison(sessions.engine, ACTOR, saved[key])
        assert changed.value.code == "comparison_reference_snapshot_changed"

    summary = compare_eval.summarize(rows)
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"qdrant_version": qdrant_version, "ollama_version": ollama_version,
                                "embedding_version": embedder.version, "rrf_k": settings.reference_rrf_k,
                                "rrf_weights": [str(settings.reference_rrf_bm25_weight),
                                                str(settings.reference_rrf_dense_weight)],
                                "approvals": approvals, "generations": generations, "scenarios": rows,
                                "summary": summary, "saved_reference_rejected_after_change": ["M03", "M01"],
                                "manifest_replaced_after_retrieval": {"comparison": 409, "saved_verdict": 409},
                                "no_authoritative_manifest": asdict(no_catalog)},
                               ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
    for case, row in zip(compare_eval.SCENARIOS, rows, strict=True):
        assert row["actual"] == case.expected, row
    by_key = {row["key"]: row for row in rows}
    assert by_key["U05"]["reason"] == "incomplete_reference_binding"
    assert by_key["U01"]["reason"] == "missing_required_parameter"
    recovered = by_key["V05"]
    assert not recovered["input_verified_fields"] and recovered["comparison"]["extraction_incomplete"]
    assert recovered["comparison"]["claim"]["citation"]["text"] == f"{compare_eval.CURRENT}: 2,5 A"
    assert by_key["A01"]["reason"] == "reference_access_denied"
    assert all(by_key[key]["reason"] == "comparison_reference_snapshot_changed" for key in ("A02", "A03"))
    assert [row["changes_after_retrieval"] for row in rows[-2:]] == [["acl_policy_revision_incremented"],
                                                                    ["reference_archived"]]
