"""Opt-in real inference smoke against an already installed Ollama model."""

import math
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from docx import Document

from backend.references.models import DocumentVersion
from backend.references.storage import LocalOriginalStorage, sha256
from backend.retrieval.chunks import DEFAULT_MAX_CHARS, build_chunks
from backend.retrieval.indexer import (
    EmbeddingInputTooLong, _dense_vectors, _search_text, configured_embeddings, embedding_signature,
)
from backend.retrieval.qdrant import service_url
from evaluation.c2_hybrid_corpus import CASES


pytestmark = pytest.mark.external


def test_installed_ollama_embeddings_rank_related_synthetic_texts(ollama_embedding_settings):
    settings = ollama_embedding_settings
    with httpx.Client(base_url=service_url(settings.reference_embedding_url), timeout=90, trust_env=False) as client:
        model = configured_embeddings(client, settings)
        assert embedding_signature(model) == embedding_signature(model)
        documents = _dense_vectors(model, [case.title + "\n" + case.clause for case in CASES])
        queries = _dense_vectors(model, [case.semantic_query for case in CASES], query=True)
        assert len({tuple(vector) for vector in documents}) == len(CASES)
        for index, query in enumerate(queries):
            scores = [math.fsum(a * b for a, b in zip(vector, query, strict=True)) /
                      (math.hypot(*vector) * math.hypot(*query)) for vector in documents]
            print(f"{CASES[index].title}: cosine={[round(score, 4) for score in scores]}")
            assert scores[index] > max(score for other, score in enumerate(scores) if other != index)


def test_installed_ollama_checks_context_after_adding_chunk_headings(ollama_embedding_settings, tmp_path):
    settings = ollama_embedding_settings
    document = Document()
    heading = "Параметры, допуски и требования IEC 60529 IP67 М12×1,5 24 В A-010/2 "
    for level in range(1, 10):
        document.add_heading((heading * 3)[:160], level=level)
    paragraph = (heading * 30)[:DEFAULT_MAX_CHARS]
    document.add_paragraph(paragraph)
    buffer = BytesIO()
    document.save(buffer)
    data = buffer.getvalue()
    digest = sha256(data)
    storage = LocalOriginalStorage(tmp_path / "references")
    version = DocumentVersion(id=uuid4(), document_id=uuid4(), status="approved", sha256=digest,
                              size_bytes=len(data), storage_key=storage.put(data, digest))
    chunk, = [item for item in build_chunks(version, storage, settings) if item.text == paragraph]
    text = _search_text(chunk)
    with httpx.Client(base_url=service_url(settings.reference_embedding_url), timeout=90, trust_env=False) as client:
        model = configured_embeddings(client, settings)
        assert len(_dense_vectors(model, [text])[0]) == settings.reference_embedding_dimension
        response = client.post("api/embed", json={
            "model": settings.reference_embedding_model, "input": "search_document: " + text,
            "truncate": False, "options": {"num_ctx": settings.reference_embedding_context},
        }).raise_for_status().json()
        observed_tokens = response["prompt_eval_count"]
        print(f"Contextualized chunk: {len(text)} characters, {observed_tokens} Ollama tokens")
        assert 0 < observed_tokens <= settings.reference_embedding_context
        small_context = settings.model_copy(update={"reference_embedding_context": 128})
        with pytest.raises(EmbeddingInputTooLong):
            configured_embeddings(client, small_context).embed([text])
