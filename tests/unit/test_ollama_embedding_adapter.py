import json

import httpx
import pytest

from backend.retrieval.indexer import EmbeddingInputTooLong, IndexingError, OllamaEmbeddings, _dense_vectors


MODEL = "nomic-embed-text:latest"
DIGEST = "a" * 64


@pytest.fixture
def ollama():
    calls = []

    def start(*, digests=(DIGEST,), context=2048, response=None):
        iterator = iter(digests)
        current = None

        def handle(request):
            nonlocal current
            data = json.loads(request.content) if request.content else None
            calls.append((request.url.path, data))
            if request.url.path == "/api/tags":
                current = next(iterator, current)
                return httpx.Response(200, json={"models": [{"name": MODEL, "digest": current}]})
            if request.url.path == "/api/show":
                return httpx.Response(200, json={
                    "capabilities": ["embedding"],
                    "model_info": {"general.architecture": "nomic-bert", "nomic-bert.embedding_length": 2,
                                   "nomic-bert.context_length": context},
                })
            assert request.url.path == "/api/embed"
            return response if response is not None else httpx.Response(200, json={
                "model": MODEL, "embeddings": [[1.0, 0.0] for _ in data["input"]],
            })

        client = httpx.Client(base_url="http://127.0.0.1:11434/", transport=httpx.MockTransport(handle))
        return OllamaEmbeddings(client, model=MODEL, digest=f"sha256:{DIGEST}", dimension=2, context=2048)

    return start, calls


def test_ollama_orders_inputs_and_checks_digest_before_and_after_each_batch(ollama):
    start, calls = ollama
    embedder = start()
    assert _dense_vectors(embedder, ["IP67", "24 V"]) == [[1, 0], [1, 0]]
    assert _dense_vectors(embedder, ["Rated voltage"], query=True) == [[1, 0]]
    assert [path for path, _ in calls] == [
        "/api/tags", "/api/show", "/api/embed", "/api/tags", "/api/tags", "/api/embed", "/api/tags",
    ]
    assert calls[2][1] == {
        "model": MODEL, "input": ["search_document: IP67", "search_document: 24 V"],
        "truncate": False, "options": {"num_ctx": 2048},
    }
    assert calls[5][1]["input"] == ["search_query: Rated voltage"]
    assert embedder.version == f"{MODEL}@sha256:{DIGEST}"


@pytest.mark.parametrize("digests", [("b" * 64,), (DIGEST, "b" * 64)])
def test_ollama_digest_change_rejects_vectors(ollama, digests):
    start, _ = ollama
    with pytest.raises(IndexingError, match="digest changed"):
        start(digests=digests).embed(["IP67"])


def test_ollama_rejects_context_larger_than_model_metadata(ollama):
    start, calls = ollama
    with pytest.raises(IndexingError, match="context or capabilities"):
        start(context=1024).embed(["IP67"])
    assert all(path != "/api/embed" for path, _ in calls)


def test_ollama_surfaces_truncation_error_without_retry(ollama):
    start, calls = ollama
    result = httpx.Response(400, json={"error": "the input length exceeds the context length"})
    with pytest.raises(EmbeddingInputTooLong, match="2048"):
        start(response=result).embed_queries(["overlong text"])
    assert [data["truncate"] for path, data in calls if path == "/api/embed"] == [False]
