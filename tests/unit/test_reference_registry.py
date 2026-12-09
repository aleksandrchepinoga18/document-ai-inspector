import hashlib
import io
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from pydantic import SecretStr

from backend.api.references import verified_identity
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.extraction.service import run_extraction
from backend.main import create_app
from backend.references import database
from backend.references.service import Identity, parameter_rows
from backend.references.storage import LocalOriginalStorage, sha256
from evaluation.b1_corpus import corpus
from evaluation.b1_extraction import mock_transport


ALEMBIC_PATH = Path(__file__).resolve().parents[2] / "backend/references/alembic.ini"


def test_original_storage_is_idempotent_and_rejects_replaced_bytes(tmp_path, valid_docx):
    storage = LocalOriginalStorage(tmp_path / "objects")
    digest = hashlib.sha256(valid_docx).hexdigest()
    key = storage.put(valid_docx, digest)
    original = storage.root / key
    before = original.stat().st_mtime_ns
    assert storage.put(valid_docx, digest) == key
    assert storage.read(key, digest, len(valid_docx)) == valid_docx
    assert original.stat().st_mtime_ns == before
    original.write_bytes(bytes(len(valid_docx)))
    with pytest.raises(DocumentError, match="хеш"):
        storage.read(key, digest, len(valid_docx))
    with pytest.raises(DocumentError, match="хеш"):
        storage.put(valid_docx, digest)
    assert original.read_bytes() == bytes(len(valid_docx))
    assert list(storage.root.iterdir()) == [original]


def test_original_storage_refuses_traversal_and_forged_hash(tmp_path):
    storage = LocalOriginalStorage(tmp_path)
    with pytest.raises(DocumentError) as traversal:
        storage.read("../secret.docx", sha256(b"data"), 4)
    assert traversal.value.code == "reference_integrity"
    with pytest.raises(DocumentError) as wrong_hash:
        storage.put(b"data", sha256(b"different"))
    assert wrong_hash.value.code == "reference_integrity"
    assert not list(tmp_path.iterdir())


def test_registry_regression_persists_only_grounded_b1_candidates(llm_settings):
    case = next(case for case in corpus() if case.id == "invented_evidence")
    result = run_extraction(case.data, llm_settings, "ollama", parser="ooxml", transport=mock_transport(case))
    parameter, = parameter_rows(result)
    assert len(result.fields) == 3
    assert parameter.normalized_value == {"kind": "number", "value": "220"}
    assert parameter.evidence.source_id == case.gold[0].source_id
    assert parameter.evidence.quote == case.gold[0].quote
    result.fields[0].quote_end += 1
    with pytest.raises(DocumentError) as exc:
        parameter_rows(result)
    assert exc.value.code == "reference_evidence_invalid"


def test_registry_opt_in_and_identity_is_not_taken_from_http(monkeypatch, tmp_path):
    settings = Settings(_env_file=None, reference_storage_dir=tmp_path)
    assert "/reference-documents" not in create_app(settings).openapi()["paths"]
    monkeypatch.setattr(database, "create_registry_engine", lambda _, **kw: SimpleNamespace(dispose=lambda: None))
    monkeypatch.setattr(database, "verify_runtime_role", lambda _: None)
    monkeypatch.setattr(database, "registry_sessions", lambda _: None)
    configured = settings.model_copy(update={"reference_database_url": SecretStr("mock")})
    assert "reference_database_url" not in configured.model_dump(mode="json")
    app = create_app(configured)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        endpoint = f"/reference-documents/versions/{uuid4()}/approve"
        request = {"expected_active_version_id": None}
        assert client.post(endpoint, json=request, headers={"X-Approved-By": "admin"}).status_code == 401
        assert client.post(endpoint, json={**request, "approved_by": "admin"}).status_code == 401
        app.dependency_overrides[verified_identity] = lambda: Identity("unprivileged")
        assert client.post(endpoint, json=request).status_code == 403
        app.dependency_overrides[verified_identity] = lambda: Identity("editor", may_manage_references=True)
        assert client.post(endpoint, json={**request, "approved_by": "admin"}).status_code == 422
        assert client.post("/reference-documents", json={"title": " "}).status_code == 422
        assert client.get("/documents/options").status_code == 200
    app.dependency_overrides.clear()
    with TestClient(app, client=("192.0.2.1", 50000)) as client:
        assert client.get("/reference-documents").status_code == 401


def test_all_reference_routes_fail_closed_before_data_access(monkeypatch, tmp_path, valid_docx):
    from backend.api.references import router

    app = create_app(Settings(_env_file=None, data_dir=tmp_path))
    app.include_router(router)
    root = "/reference-documents"
    doc = f"{root}/{uuid4()}"
    version = f"{root}/versions/{uuid4()}"
    body = {"title": "Test", "document_type": "Specification"}
    writes = [
        ("POST", root, {"json": body}), ("PUT", doc, {"json": body}), ("DELETE", doc, {}),
        ("POST", doc + "/versions", {"files": {"file": ("sample.docx", valid_docx)}, "data": {"version_number": "1"}}),
        ("POST", version + "/extractions", {"json": {"request_id": str(uuid4())}}),
        ("POST", version + "/approve", {"json": {"expected_active_version_id": None}}),
        ("POST", version + "/archive", {}),
    ]
    reads = [root, doc, doc + "/versions", doc + "/current",
             version, version + "/parameters", version + "/original"]
    # No registry instance: any accidental access would hit an error before a DB is opened.
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        for method, path, kwargs in writes:
            assert client.request(method, path, **kwargs, headers={"X-User": "admin"}).status_code == 401
        for path in reads:
            assert client.get(path).status_code == 401
        monkeypatch.setitem(app.dependency_overrides, verified_identity, lambda: Identity("reader", may_read_references=True))
        for method, path, kwargs in writes:
            assert client.request(method, path, **kwargs).status_code == 403
        monkeypatch.setitem(app.dependency_overrides, verified_identity, lambda: Identity("writer", may_manage_references=True))
        assert client.get(version + "/original").status_code == 403
        app.state.reference_registry = SimpleNamespace(download=lambda _: valid_docx)
        tenant = Identity("tenant", may_read_references=True, may_manage_references=True, organization_id=uuid4())
        monkeypatch.setitem(app.dependency_overrides, verified_identity, lambda: tenant)
        assert client.get(version + "/original").status_code == 403
        assert client.put(doc, json={"title": "Changed", "document_type": "Specification"}).status_code == 403
        monkeypatch.setitem(app.dependency_overrides, verified_identity, lambda: Identity("reader", may_read_references=True))
        assert client.get(version + "/original").content == valid_docx


def test_reference_dsn_is_excluded_from_all_document_subprocesses(monkeypatch, tmp_path, valid_docx, llm_settings):
    from backend.documents.profiles import load_profile
    from backend.documents.renderer import run_libreoffice
    from backend.llm.runner import run_llm_analysis
    from backend.pipeline.checker import check_document

    for name in ("REFERENCE_DATABASE_URL", "reference_migration_database_url",
                 "REFERENCE_BOOTSTRAP_DATABASE_URL", "REFERENCE_DB_PASSWORD", "C1_TEST_DATABASE_URL",
                 "C1_RUNTIME_TEST_DATABASE_URL"):
        monkeypatch.setenv(name, "fixture-secret")
    monkeypatch.setenv("C1_FIXTURE_KEEP", "ordinary")
    children = []

    def run(command, **kwargs):
        children.append((command, kwargs["env"], kwargs["input"]))
        return SimpleNamespace(returncode=1)

    def popen(command, **kwargs):
        children.append((command, kwargs["env"], ""))
        return SimpleNamespace(wait=lambda **_: 0)

    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr("subprocess.Popen", popen)
    settings = llm_settings.model_copy(update={"data_dir": tmp_path, "reference_database_url": SecretStr("fixture-secret")})
    with pytest.raises(DocumentError):
        check_document(valid_docx, "sample.docx", load_profile("default"), settings)
    run_llm_analysis(tmp_path / "source.docx", settings, "ollama", timeout=1)
    assert run_libreoffice(["fixture"], 1) == 0
    assert len(children) == 3
    for _, env, stdin in children:
        assert env["C1_FIXTURE_KEEP"] == "ordinary"
        assert not any(key.upper().startswith(("REFERENCE_", "C1_TEST_DATABASE_URL")) for key in env)
        assert "C1_RUNTIME_TEST_DATABASE_URL" not in env
        assert "fixture-secret" not in stdin
    assert children[1][1]["OLLAMA_API_KEY"] == llm_settings.ollama_api_key.get_secret_value()


@pytest.mark.parametrize("dsn", [
    "postgresql+psycopg://postgres:fixture-secret@localhost/c1",
    "postgresql+psycopg://c1_runtime:fixture-secret@localhost/c1?user=postgres",
])
def test_runtime_dsn_rejects_admin_and_identity_overrides(dsn):
    with pytest.raises(ValueError) as exc:
        database.postgres_url(dsn, role=database.RUNTIME_ROLE)
    assert "fixture-secret" not in str(exc.value)


def test_offline_alembic_renders_postgres_guards_without_credentials(monkeypatch):
    monkeypatch.setenv("REFERENCE_DATABASE_URL", "postgresql+psycopg://user:fixture-secret@localhost/refs_test")
    from backend.core.config import get_settings
    get_settings.cache_clear()
    output = io.StringIO()
    try:
        command.upgrade(Config(str(ALEMBIC_PATH), output_buffer=output), "head", sql=True)
    finally:
        get_settings.cache_clear()
    sql = output.getvalue()
    assert "CREATE UNIQUE INDEX uq_reference_current" in sql
    assert "CREATE TRIGGER reference_version_guard" in sql
    assert "reference_schema_revision" in sql and "fixture-secret" not in sql
    assert "SECURITY DEFINER SET search_path TO pg_catalog" in sql
    assert "0008_project_organization_acl" in sql
    assert "reference_project_matches_organization(uuid,uuid) FROM PUBLIC" in sql
