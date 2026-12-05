from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import httpx
import pytest

from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.references.models import DocumentVersion
from backend.references.storage import LocalOriginalStorage, sha256
from backend.retrieval import indexer
from backend.retrieval.policy import EligibleVersion
from backend.retrieval.qdrant import Qdrant, QdrantError


@pytest.fixture
def corpus(tmp_path, valid_docx, monkeypatch, index_services):
    primary = MagicMock()
    conn = primary.connect.return_value.execution_options.return_value.__enter__.return_value
    conn.scalar.return_value = True
    session = MagicMock()
    monkeypatch.setattr(indexer, "registry_sessions", lambda _: lambda: session)
    session.__enter__.return_value = session
    digest = sha256(valid_docx)
    storage = LocalOriginalStorage(tmp_path / "references")
    key = storage.put(valid_docx, digest)
    version = DocumentVersion(id=uuid4(), document_id=uuid4(), status="approved",
                              sha256=digest, size_bytes=len(valid_docx), storage_key=key)
    session.get.return_value = version
    monkeypatch.setattr(indexer, "preferred_extraction", lambda *_: None)
    eligible = EligibleVersion(version.id, 1, version.document_id, uuid4(), "contract", "controller", "r1", digest,
                               datetime(2026, 1, 1, tzinfo=timezone.utc), None)
    snapshots = {eligible.project_id: (eligible,)}
    monkeypatch.setattr(indexer, "list_indexable_versions", lambda _, project: snapshots.get(project, ()))

    def run(project=eligible.project_id, embedder=index_services.embedder):
        return indexer.reconcile_project(primary, storage, Settings(_env_file=None),
                                         index_services.qdrant, project, embedder)

    return run, snapshots, eligible, conn, storage, version


def test_index_is_idempotent_and_records_vectors_and_provenance(corpus, index_services):
    run, snapshots, eligible, *_ = corpus
    first = run()
    configured = index_services.collections[first.collection]
    points = configured["points"]
    assert first.points == len(points) > 0
    assert configured["config"]["params"]["sparse_vectors"] == {"bm25": {"modifier": "idf"}}
    for pid, point in points.items():
        payload = point["payload"]
        assert payload["chunk_id"] == pid
        assert payload["anchor"]["source_id"].startswith("word/document.xml:")
        assert payload["eligibility_key"] == f"{eligible.version_id}:1"
        assert payload["source_hash"] == eligible.source_hash
        assert set(point["vector"]) == {"dense", "bm25"}
    assert not run().changed
    snapshots[eligible.project_id] = (replace(eligible, policy_revision=2),)
    second = run()
    assert second.changed and second.collection != first.collection
    assert index_services.collections[second.collection]["points"].keys() == points.keys()


def test_exact_technical_tokens_and_bm25_weight_excludes_idf():
    assert indexer._tokens("М12×1,5 A-010/2 50% °C") == ["М12×1,5", "A-010/2", "50%", "°C"]
    counts = indexer.Counter({"ip67": 2})
    assert indexer._sparse(counts, {"ip67": 0}, 2) == {"indices": [0], "values": [pytest.approx(1.375)]}


def test_upload_failure_preserves_active_and_next_run_recovers(corpus, index_services):
    run, snapshots, eligible, *_ = corpus
    previous = run()
    snapshots[eligible.project_id] = (replace(eligible, policy_revision=2),)
    index_services.upload = Mock(side_effect=httpx.ReadTimeout("interrupted upload"))
    with pytest.raises(QdrantError, match="points failed"):
        run()
    assert list(index_services.aliases.values()) == [previous.collection]
    index_services.upload = None
    assert run().collection != previous.collection
    assert previous.collection in index_services.collections


def test_partial_upload_does_not_activate(corpus, index_services, monkeypatch):
    run, *_ = corpus
    upsert = index_services.qdrant.upsert
    monkeypatch.setattr(index_services.qdrant, "upsert", lambda generation, points: upsert(generation, points[:-1]))
    with pytest.raises(indexer.IndexingError, match="point IDs"):
        run()
    assert not index_services.aliases


def test_changed_policy_during_upload_prevents_publication(corpus, index_services):
    run, snapshots, eligible, *_ = corpus
    previous = run()
    snapshots[eligible.project_id] = (replace(eligible, policy_revision=2),)
    index_services.upload = lambda: snapshots.update({eligible.project_id: (replace(eligible, policy_revision=3),)})
    with pytest.raises(indexer.IndexingError, match="eligibility changed"):
        run()
    assert list(index_services.aliases.values()) == [previous.collection]


def test_busy_project_cannot_publish(corpus, index_services):
    run, _, _, conn, *_ = corpus
    conn.scalar.return_value = False
    with pytest.raises(indexer.IndexingError, match="Another process"):
        run()
    assert not index_services.aliases


def test_empty_projects_and_revocation_replace_previous_generation(corpus, index_services):
    run, snapshots, eligible, *_ = corpus
    previous = run()
    other = run(uuid4())
    assert other.changed and other.points == 0
    del snapshots[eligible.project_id]
    current = run()
    assert current.points == 0 and current.collection != previous.collection
    assert sorted(index_services.aliases.values()) == sorted([current.collection, other.collection])
    assert not run().changed


def test_checksum_failure_stops_before_upload(corpus, index_services):
    run, _, _, _, storage, version = corpus
    path = storage.root / version.storage_key
    data = path.read_bytes()
    path.write_bytes(b"!" + data[1:])
    with pytest.raises(DocumentError) as error:
        run()
    assert error.value.code == "reference_integrity"
    assert not index_services.collections


def test_no_embedding_provider_or_test_vectors_to_real_adapter(corpus, index_services):
    run, *_ = corpus
    with pytest.raises(indexer.IndexingError, match="required"):
        run(embedder=None)
    index_services.qdrant.allows_test_embeddings = Qdrant.allows_test_embeddings
    with pytest.raises(indexer.IndexingError, match="Test embeddings"):
        run()
    assert not index_services.collections


def test_zero_vectors_do_not_publish(corpus, index_services, monkeypatch):
    run, *_ = corpus
    monkeypatch.setattr(index_services.embedder, "embed", lambda texts: [[0, 0] for _ in texts])
    with pytest.raises(indexer.IndexingError, match="invalid dense"):
        run()
    assert not index_services.aliases
