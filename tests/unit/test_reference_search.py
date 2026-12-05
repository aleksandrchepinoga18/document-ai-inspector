from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pytest
from docx import Document
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import OperationalError

from backend.api.references import verified_identity
from backend.api.retrieval import retrieval_services, router
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.references.models import DocumentVersion
from backend.references.service import Identity
from backend.references.storage import LocalOriginalStorage, sha256
from backend.retrieval import indexer, search
from backend.retrieval.policy import EligibleVersion, RetrievalCriteria, VersionRevision


@pytest.fixture
def demo(tmp_path, monkeypatch, index_services):
    document = Document()
    document.add_paragraph("ГОСТ 12.2.007.0-75 IP67 М12×1,5 24 В A-010/2")
    document.add_paragraph("Другой раздел")
    buffer = BytesIO()
    document.save(buffer)
    data = buffer.getvalue()
    digest = sha256(data)
    storage = LocalOriginalStorage(tmp_path / "references")
    version = DocumentVersion(id=uuid4(), document_id=uuid4(), status="approved", version_number="r1",
                              sha256=digest, size_bytes=len(data), storage_key=storage.put(data, digest))
    project = uuid4()
    criteria = RetrievalCriteria(project, "contract", "controller", "r1")
    eligible = EligibleVersion(version.id, 1, version.document_id, project, "contract", "controller", "r1",
                               digest, datetime(2000, 1, 1, tzinfo=timezone.utc), None)
    identity = Identity("reader", may_read_references=True)
    primary = MagicMock()
    primary.connect.return_value.execution_options.return_value.__enter__.return_value.scalar.return_value = True
    settings = Settings(_env_file=None)
    session = MagicMock()
    session.__enter__.return_value = session
    session.get.return_value = version
    for module in (indexer, search):
        monkeypatch.setattr(module, "registry_sessions", lambda _: lambda: session)
        monkeypatch.setattr(module, "preferred_extraction", lambda *_: None)
    state = SimpleNamespace(eligible=(eligible,), checked=Mock(return_value=(eligible,)))
    monkeypatch.setattr(indexer, "list_indexable_versions", lambda *_: state.eligible)
    monkeypatch.setattr(search, "list_eligible_versions", lambda _, __, requested: (
        state.eligible if requested.project_id == project else ()
    ))
    monkeypatch.setattr(search, "has_project_grant", lambda _, __, requested: requested == project)
    monkeypatch.setattr(search, "check_eligible_versions", state.checked)
    qdrant, embedding = index_services.qdrant, index_services.embedder
    published = indexer.reconcile_project(primary, storage, settings, qdrant, project, embedding)

    def run(query="IP67", **options):
        return search.search_references(
            primary, storage, settings, qdrant, embedding, options.pop("identity", identity),
            options.pop("criteria", criteria), query, **options,
        )

    return SimpleNamespace(run=run, collection=published.collection, primary=primary, storage=storage,
                           settings=settings, project=project, qdrant=qdrant, embedder=embedding,
                           identity=identity, criteria=criteria, version=eligible, state=state)


@pytest.mark.parametrize(("mode", "branches"), [
    ("bm25_only", ["bm25"]), ("dense_only", ["dense"]), ("hybrid_rrf", ["bm25", "dense"]),
])
def test_search_modes(demo, index_services, mode, branches):
    result = demo.run(mode=mode)
    assert result.mode == mode and result.hits
    assert [query["using"] for _, query in index_services.queries] == branches
    filters = [query["filter"] for _, query in index_services.queries]
    assert all(item == filters[0] for item in filters)
    assert {"key": "eligibility_key", "match": {"any": [f"{demo.version.version_id}:1"]}} in filters[0]["must"]
    assert {"key": "revision", "match": {"value": "r1"}} in filters[0]["must"]
    assert demo.state.checked.call_args.args[-1] == {VersionRevision(demo.version.version_id, 1)}


@pytest.mark.parametrize("query", ["12.2.007.0-75", "ip67", "м12×1,5", "24 в", "a-010/2"])
def test_bm25_matches_exact_technical_tokens(demo, index_services, monkeypatch, query):
    monkeypatch.setattr(demo.embedder, "embed", Mock(side_effect=AssertionError("BM25 does not call embeddings")))
    hit, = demo.run(query, mode="bm25_only").hits
    assert "ГОСТ 12.2.007.0-75" in hit.chunk.text
    assert set(index_services.queries[-1][1]["query"]["values"]) == {1.0}


def test_alias_change_does_not_change_physical_collection(demo, index_services):
    def change_alias(_, request):
        if request["using"] == "bm25":
            alias = f"reference_chunks_{demo.project.hex}_active"
            index_services.aliases[alias] = "newly_active_collection"

    index_services.query = change_alias
    assert demo.run().hits
    assert [collection for collection, _ in index_services.queries] == [demo.collection, demo.collection]


@pytest.mark.parametrize("change", ["revoked", "acl_revision", "source_hash"])
def test_final_sql_change_discards_stale_results(demo, change):
    demo.state.checked.return_value = {
        "revoked": (), "acl_revision": (replace(demo.version, policy_revision=2),),
        "source_hash": (replace(demo.version, source_hash="0" * 64),),
    }[change]
    with pytest.raises(DocumentError) as changed:
        demo.run()
    assert changed.value.status_code == 409
    demo.state.checked.assert_called_once()


def test_unpermitted_project_does_not_access_qdrant(demo, index_services):
    with pytest.raises(DocumentError) as denied:
        demo.run(criteria=replace(demo.criteria, project_id=uuid4()))
    assert denied.value.status_code == 403
    assert not index_services.queries


def test_database_failure_does_not_return_hits(demo):
    demo.state.checked.side_effect = OperationalError(None, None, OSError("database unavailable"))
    with pytest.raises(DocumentError) as error:
        demo.run()
    assert error.value.status_code == 503


@pytest.mark.parametrize("problem", ["deployment", "probe", "missing_manifest", "metric", "tokenizer", "vocabulary"])
def test_incompatible_generation_or_embedding_fails_closed(demo, index_services, monkeypatch, problem):
    config = index_services.collections[demo.collection]["config"]
    if problem == "deployment":
        demo.embedder.deployment = "different deployment"
    elif problem == "probe":
        monkeypatch.setattr(demo.embedder, "embed", lambda texts: [[2.0, float(len(t))] for t in texts])
    elif problem == "missing_manifest":
        del config["metadata"]
    elif problem == "metric":
        config["params"]["vectors"]["dense"]["distance"] = "Dot"
    elif problem == "vocabulary":
        config["metadata"]["vocabulary"].append("я")
    else:
        config["metadata"]["tokenizer_version"] = "different tokenizer"
    with pytest.raises(DocumentError) as error:
        demo.run()
    assert error.value.status_code == 503
    assert all(body["using"] != "dense" for _, body in index_services.queries)


def test_empty_generation_for_authorized_reader(demo, index_services):
    demo.state.eligible = ()
    indexer.reconcile_project(demo.primary, demo.storage, demo.settings, demo.qdrant, demo.project, demo.embedder)
    assert demo.run().hits == ()
    assert not index_services.queries


def test_rrf_ties_are_sorted_by_chunk_id(demo):
    low, high = sorted([uuid4(), uuid4()])
    left = [(high, demo.version, 1.0), (low, demo.version, 0.5)]
    right = list(reversed(left))
    weights = Decimal("0.5"), Decimal("0.5")
    fused = search._fuse((left, right), 60, weights)
    assert fused == search._fuse((right, left), 60, weights)
    assert [item[0] for item in fused] == [low, high]
    assert fused[0][2] == pytest.approx(1 / 61 + 1 / 62)


def test_weighted_rrf_respects_branch_settings(monkeypatch, demo, index_services):
    monkeypatch.setenv("REFERENCE_RRF_BM25_WEIGHT", "0.3")
    monkeypatch.setenv("REFERENCE_RRF_DENSE_WEIGHT", "0.7")
    settings = Settings(_env_file=None)
    demo.settings.reference_rrf_bm25_weight = settings.reference_rrf_bm25_weight
    demo.settings.reference_rrf_dense_weight = settings.reference_rrf_dense_weight
    fuse = Mock(wraps=search._fuse)
    monkeypatch.setattr(search, "_fuse", fuse)
    assert demo.run().hits
    assert [query["using"] for _, query in index_services.queries] == ["bm25", "dense"]
    _, k, weights = fuse.call_args.args
    assert k == 60 and weights == (Decimal("0.3"), Decimal("0.7"))

    left_id, right_id = uuid4(), uuid4()
    left = [(left_id, demo.version, 1.0), (right_id, demo.version, 0.5)]
    right = list(reversed(left))
    fused = fuse((left, right), k, weights)
    assert [item[0] for item in fused] == [right_id, left_id]
    assert fused[0][2] == pytest.approx(1.4 / 61 + 0.6 / 62)
    assert fuse((left, right), k, weights[::-1])[0][0] == left_id


@pytest.mark.parametrize("weight", ["0", "-0.1", "1.1", "NaN", "Infinity"])
def test_settings_reject_invalid_rrf_weight(weight):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, reference_rrf_bm25_weight=weight)


def test_payload_text_cannot_inject_an_assertion(demo, index_services):
    for point in index_services.collections[demo.collection]["points"].values():
        point["payload"]["text"] = "Утверждение о несоответствии"
    result = demo.run()
    assert result == demo.run()
    assert all("несоответствии" not in hit.chunk.text for hit in result.hits)


def test_rest_route_requires_verified_identity_and_keeps_response_grounded(demo):
    app = FastAPI()
    app.include_router(router)
    app.state.reference_primary = demo.primary
    app.state.reference_registry = SimpleNamespace(storage=demo.storage)
    app.state.settings = demo.settings

    @app.exception_handler(DocumentError)
    async def handle(_: Request, exc: DocumentError):
        return JSONResponse(status_code=exc.status_code, content={"code": exc.code})

    app.dependency_overrides[retrieval_services] = lambda: (demo.qdrant, demo.embedder)
    body = {"project_id": str(demo.project), "authority": "contract", "scope": "controller", "query": "IP67",
            "mode": "bm25_only"}
    with TestClient(app) as client:
        assert client.post("/reference-search", json=body, headers={"X-User-ID": "reader"}).status_code == 401
        app.dependency_overrides[verified_identity] = lambda: demo.identity
        response = client.post("/reference-search", json=body)
        assert response.status_code == 200
        hit, = response.json()["hits"]
        assert hit["chunk"]["anchor"]["source_id"].startswith("word/document.xml:")
        assert hit["revision"] == "r1"
