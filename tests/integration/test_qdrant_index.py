"""Opt-in REST contract check against an explicitly supplied test Qdrant."""

import os
from uuid import uuid4

import httpx
import pytest

from backend.retrieval.qdrant import Qdrant, service_url
from backend.retrieval import indexer, search
from backend.retrieval.chunks import CHUNKER_VERSION, PARSER_VERSION


@pytest.mark.external
def test_qdrant_sparse_generation_and_atomic_alias_change():
    url = os.getenv("REFERENCE_QDRANT_TEST_URL")
    if not url:
        pytest.skip("Set REFERENCE_QDRANT_TEST_URL to an isolated test Qdrant")
    key = os.getenv("REFERENCE_QDRANT_TEST_API_KEY")
    with httpx.Client(base_url=service_url(url), headers={"api-key": key} if key else {},
                      timeout=30, trust_env=False) as client:
        qdrant = Qdrant(client)
        qdrant.verify_version()
        prefix = f"reference_contract_test_{uuid4().hex}"
        old, new, alias = (f"{prefix}_{name}" for name in ("g1", "g2", "active"))
        point_id = str(uuid4())
        metadata = {"fingerprint": "fixture", "vocabulary": ["ip67"]}
        qdrant.create(old, 2, metadata)
        qdrant.upsert(old, [{"id": point_id, "payload": {"exact_terms": ["IP67"]},
                             "vector": {"dense": [1.0, 0.0], "bm25": {"indices": [0], "values": [1.0]}}}])
        assert qdrant.point_ids(old) == {point_id}
        assert qdrant.metadata(old) == metadata
        qdrant.activate(alias, None, old)
        assert qdrant.active_collection(alias) == old
        result = client.post(f"collections/{alias}/points/query", json={
            "using": "bm25", "query": {"indices": [0], "values": [1.0]}, "limit": 1,
        })
        result.raise_for_status()
        assert result.json()["result"]["points"][0]["id"] == point_id
        qdrant.create(new, 2, metadata)
        qdrant.activate(alias, old, new)
        assert qdrant.active_collection(alias) == new and qdrant.point_ids(new) == set()
        assert qdrant.point_ids(old) == {point_id}


@pytest.mark.external
def test_qdrant_search_reads_actual_pinned_generation_schema(index_services):
    url = os.getenv("REFERENCE_QDRANT_TEST_URL")
    if not url:
        pytest.skip("Set REFERENCE_QDRANT_TEST_URL to an isolated test Qdrant")
    key = os.getenv("REFERENCE_QDRANT_TEST_API_KEY")
    with httpx.Client(base_url=service_url(url), headers={"api-key": key} if key else {},
                      timeout=30, trust_env=False) as client:
        adapter = Qdrant(client)
        project = uuid4()
        prefix = f"reference_chunks_{project.hex}"
        collection = f"{prefix}_g{'a' * 24}_{'b' * 12}"
        embedder = index_services.embedder
        vocabulary = ["ip67"]
        manifest = {
            "project_id": str(project), "embedding_version": embedder.version, "embedding_dimension": 2,
            "embedding_deployment": embedder.deployment, "dense_distance": "Cosine", "point_count": 1,
            "embedding_signature": indexer.embedding_signature(embedder), "parser_version": PARSER_VERSION,
            "chunker_version": CHUNKER_VERSION, "tokenizer_version": indexer._TOKENIZER_VERSION,
            "index_config_version": indexer._INDEX_CONFIG_VERSION, "fingerprint": "a" * 64,
            "vocabulary": vocabulary, "vocabulary_sha256": indexer.vocabulary_digest(vocabulary),
            "bm25": {"k1": 1.2, "b": 0.75, "avgdl": 1, "idf": "qdrant"},
        }
        adapter.create(collection, 2, manifest)
        adapter.activate(f"{prefix}_active", None, collection)
        assert search._generation(adapter, project, embedder) == (collection, manifest)
        point = str(uuid4())
        adapter.upsert(collection, [{"id": point, "payload": {"project_id": str(project)},
                                     "vector": {"dense": [1., 0.], "bm25": {"indices": [0], "values": [1.]}}}])
        filters = {"must": [{"key": "project_id", "match": {"value": str(project)}}]}
        assert adapter.query(collection, "bm25", {"indices": [0], "values": [1.]}, filters, 1)[0]["id"] == point
        assert adapter.query(collection, "dense", [1., 0.], filters, 1)[0]["id"] == point
