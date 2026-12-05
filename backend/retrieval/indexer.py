"""Reconcile one project into an immutable Qdrant generation."""

import argparse
import hashlib
import json
import math
import os
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.references.database import RUNTIME_ROLE, create_registry_engine, registry_sessions, verify_runtime_role
from backend.references.models import DocumentVersion
from backend.references.service import preferred_extraction
from backend.references.storage import LocalOriginalStorage, OriginalStorage
from backend.retrieval.chunks import CHUNKER_VERSION, PARSER_VERSION, Chunk, build_chunks
from backend.retrieval.policy import EligibleVersion, list_indexable_versions
from backend.retrieval.qdrant import Qdrant, QdrantError, service_url


_TOKENIZER_VERSION = "technical-nfc-v1"
_INDEX_CONFIG_VERSION = "project-sparse-bm25-v2"
_TOKEN = re.compile(r"[\w°µμ]+(?:[./,×+\-‑–][\w°µμ]+)*[%‰]?|[^\s]")
_K1, _B = 1.2, 0.75
_BATCH = 32


class IndexingError(RuntimeError):
    pass


class EmbeddingInputTooLong(IndexingError):
    pass


class Embeddings(Protocol):
    version: str
    dimension: int
    deployment: str
    test_only: bool

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...
    def embed_queries(self, texts: Sequence[str]) -> Sequence[Sequence[float]]: ...


class OpenAIEmbeddings:
    """Use an explicitly provisioned embedding endpoint and pinned model revision."""

    test_only = False

    def __init__(self, client: httpx.Client, *, model: str, version: str, dimension: int):
        if not model.strip():
            raise ValueError("An embedding model is required.")
        self.client, self.model, self.version, self.dimension = client, model, version, dimension
        self.deployment = hashlib.sha256(_json([str(client.base_url), model, version, dimension]).encode()).hexdigest()

    @classmethod
    def configured(cls, client: httpx.Client, settings: Settings):
        if not settings.reference_embedding_version.strip() or settings.reference_embedding_dimension is None:
            raise IndexingError("A pinned embedding model revision and dimension are required.")
        return cls(client, model=settings.reference_embedding_model,
                   version=f"{settings.reference_embedding_model}@{settings.reference_embedding_version}",
                   dimension=settings.reference_embedding_dimension)

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        try:
            response = self.client.post("embeddings", json={"model": self.model, "input": list(texts)})
            response.raise_for_status()
            body = response.json()
            rows = sorted(body["data"], key=lambda item: item["index"])
            if body["model"] != self.model or [item["index"] for item in rows] != list(range(len(texts))):
                raise ValueError("Unexpected embedding model or response indices.")
            return [item["embedding"] for item in rows]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise IndexingError("Embedding endpoint request failed or returned an invalid response.") from None

    def embed_queries(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        return self.embed(texts)


class OllamaEmbeddings:
    """Pinned local Nomic deployment with explicit nontruncating task inputs."""

    test_only = False

    def __init__(self, client: httpx.Client, *, model: str, digest: str, dimension: int, context: int):
        digest = digest.removeprefix("sha256:")
        if (not model.startswith("nomic-embed-text:") or not model.split(":", 1)[1]
                or not re.fullmatch(r"[a-f0-9]{64}", digest) or client.base_url.path != "/"):
            raise IndexingError("Ollama requires a root URL, an explicit Nomic model tag and a full model digest.")
        self.client, self.model, self.digest = client, model, digest
        self.dimension, self.context = dimension, context
        self.version = f"{model}@sha256:{digest}"
        self.deployment = hashlib.sha256(_json([
            str(client.base_url), self.version, dimension, context, "ollama-no-truncate-nomic-prefixes-v1",
        ]).encode()).hexdigest()
        self._checked_model_info = False

    def _request(self, method, path, **kwargs):
        try:
            response = self.client.request(method, path, **kwargs)
            body = response.json()
            message = body.get("error", "") if isinstance(body, dict) else ""
            if (response.status_code == 400 and isinstance(message, str) and "context length" in message.lower()):
                raise EmbeddingInputTooLong(f"Ollama rejected input exceeding the configured context ({self.context} tokens).")
            response.raise_for_status()
            if not isinstance(body, dict):
                raise ValueError("Invalid Ollama response.")
            return body
        except (httpx.HTTPError, ValueError):
            raise IndexingError("Ollama embedding API unavailable or returned an invalid response.") from None

    def _check_digest(self):
        inventory = self._request("GET", "api/tags").get("models")
        if not isinstance(inventory, list) or not any(
            isinstance(item, dict) and item.get("name") == self.model
            and item.get("digest") in {self.digest, f"sha256:{self.digest}"}
            for item in inventory
        ):
            raise IndexingError("The configured Ollama embedding model is absent or its digest changed.")

    def _embed(self, texts: Sequence[str], prefix: str) -> Sequence[Sequence[float]]:
        self._check_digest()
        if not self._checked_model_info:
            show = self._request("POST", "api/show", json={"model": self.model})
            try:
                info = show["model_info"]
                architecture = info["general.architecture"]
                dimension, context = info[f"{architecture}.embedding_length"], info[f"{architecture}.context_length"]
                if (dimension != self.dimension or type(context) is not int or self.context > context
                        or "embedding" not in show["capabilities"]):
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                raise IndexingError("Ollama model dimension, context or capabilities differ from configuration.") from None
            self._checked_model_info = True
        result = self._request("POST", "api/embed", json={
            "model": self.model, "input": [prefix + text for text in texts],
            "truncate": False, "options": {"num_ctx": self.context},
        })
        self._check_digest()
        vectors = result.get("embeddings")
        if result.get("model") != self.model or not isinstance(vectors, list):
            raise IndexingError("Ollama returned an unexpected model or invalid embedding response.")
        return vectors

    def embed(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        return self._embed(texts, "search_document: ")

    def embed_queries(self, texts: Sequence[str]) -> Sequence[Sequence[float]]:
        return self._embed(texts, "search_query: ")


def configured_embeddings(client: httpx.Client, settings: Settings) -> Embeddings:
    if settings.reference_embedding_provider == "openai":
        return OpenAIEmbeddings.configured(client, settings)
    if settings.reference_embedding_dimension is None:
        raise IndexingError("A pinned embedding dimension is required.")
    return OllamaEmbeddings(client, model=settings.reference_embedding_model,
                            digest=settings.reference_embedding_version, dimension=settings.reference_embedding_dimension,
                            context=settings.reference_embedding_context)


@dataclass(frozen=True)
class IndexResult:
    project_id: UUID
    collection: str
    points: int
    changed: bool


def _json(value) -> str:
    def encode(item):
        if isinstance(item, UUID):
            return str(item)
        if isinstance(item, datetime):
            return item.isoformat()
        raise TypeError(f"Unsupported index metadata type: {type(item).__name__}")

    return json.dumps(value, default=encode, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(unicodedata.normalize("NFC", text))


def vocabulary_digest(vocabulary: list[str]) -> str:
    return hashlib.sha256(_json(vocabulary).encode()).hexdigest()


def _search_text(chunk: Chunk) -> str:
    context = [heading.text for heading in chunk.section if heading.anchor.source_id != chunk.anchor.source_id]
    if chunk.table is not None:
        context.extend(dict.fromkeys(cell.header.text for cell in chunk.table.cells if cell.header is not None))
    if chunk.parameter is not None:
        context.append(chunk.parameter.name)
    return "\n".join([*context, chunk.text])


def _sparse(counts: Counter, vocabulary: dict[str, int], avgdl: float) -> dict:
    norm = _K1 * (1 - _B + _B * counts.total() / avgdl)
    weighted = sorted((vocabulary[token], tf * (_K1 + 1) / (tf + norm)) for token, tf in counts.items())
    return {"indices": [index for index, _ in weighted], "values": [weight for _, weight in weighted]}


def _payload(chunk: Chunk, version: EligibleVersion, embedding_version: str, exact_terms: list[str]) -> dict:
    return {
        **asdict(chunk), **asdict(version), "status": "approved",
        "eligibility_key": f"{version.version_id}:{version.policy_revision}",
        "embedding_version": embedding_version, "tokenizer_version": _TOKENIZER_VERSION,
        "index_config_version": _INDEX_CONFIG_VERSION, "exact_terms": exact_terms,
    }


def _dense_vectors(embedder: Embeddings, texts: Sequence[str], *, query: bool = False) -> Sequence[Sequence[float]]:
    vectors = embedder.embed_queries(texts) if query else embedder.embed(texts)
    if len(vectors) != len(texts):
        raise IndexingError("Embedding endpoint returned the wrong number of vectors.")
    for vector in vectors:
        if (not isinstance(vector, Sequence) or len(vector) != embedder.dimension
                or any(type(value) not in (int, float) or not math.isfinite(value) for value in vector)
                or not any(vector)):
            raise IndexingError("Embedding endpoint returned an invalid dense vector.")
    return vectors


def embedding_signature(embedder: Embeddings) -> str:
    """Detect constant and changed deployments using non-document probes."""
    vectors = _dense_vectors(embedder, ("IP67", "Момент затяжки M12×1,5 составляет 24 Н·м."))
    rounded = []
    for vector in vectors:
        norm = math.hypot(*vector)
        if not math.isfinite(norm):
            raise IndexingError("Embedding deployment returned a nonfinite probe norm.")
        rounded.append([round(value / norm, 5) or 0 for value in vector])
    if rounded[0] == rounded[1]:
        raise IndexingError("Embedding deployment returned indistinguishable probe vectors.")
    return hashlib.sha256(_json(rounded).encode()).hexdigest()


def reconcile_project(
    primary: Engine, storage: OriginalStorage, settings: Settings, qdrant: Qdrant,
    project_id: UUID, embedder: Embeddings | None,
) -> IndexResult:
    if embedder is None or not embedder.version.strip() or embedder.dimension <= 0:
        raise IndexingError("An embedding provider with an explicit version and dimension is required.")
    if embedder.test_only and not qdrant.allows_test_embeddings:
        raise IndexingError("Test embeddings cannot be published to Qdrant.")

    prefix = f"reference_chunks_{project_id.hex}"
    alias = f"{prefix}_active"
    previous = qdrant.active_collection(alias)
    if previous is not None and not previous.startswith(f"{prefix}_g"):
        raise IndexingError("The project's alias points outside its collection namespace.")

    with primary.connect().execution_options(isolation_level="READ COMMITTED") as conn:
        snapshot = list_indexable_versions(conn, project_id)

    payloads, search_texts, term_counts = [], [], []
    with registry_sessions(primary)() as session:
        for eligible in snapshot:
            version = session.get(DocumentVersion, eligible.version_id)
            if (version is None or version.status != "approved" or version.document_id != eligible.document_id
                    or version.sha256 != eligible.source_hash):
                raise IndexingError("A reference version changed during indexing. Retry the project.")
            extraction = preferred_extraction(session, version.id)
            for chunk in build_chunks(version, storage, settings, extraction=extraction):
                search = _search_text(chunk)
                search_texts.append(search)
                term_counts.append(Counter(_tokens(search.casefold())))
                payloads.append(_payload(chunk, eligible, embedder.version, sorted(set(_tokens(search)))))

    vocabulary = sorted({term for terms in term_counts for term in terms})
    avgdl = sum(terms.total() for terms in term_counts) / len(term_counts) if term_counts else 0
    metadata = {
        "project_id": str(project_id), "embedding_version": embedder.version, "embedding_dimension": embedder.dimension,
        "embedding_deployment": embedder.deployment, "dense_distance": "Cosine", "point_count": len(payloads),
        "embedding_signature": embedding_signature(embedder) if payloads else None,
        "parser_version": PARSER_VERSION, "chunker_version": CHUNKER_VERSION, "tokenizer_version": _TOKENIZER_VERSION,
        "index_config_version": _INDEX_CONFIG_VERSION, "vocabulary": vocabulary,
        "vocabulary_sha256": vocabulary_digest(vocabulary),
        "bm25": {"k1": _K1, "b": _B, "avgdl": avgdl, "idf": "qdrant"},
    }
    fingerprint = hashlib.sha256(_json([metadata, [asdict(item) for item in snapshot], payloads]).encode()).hexdigest()
    metadata["fingerprint"] = fingerprint
    payloads = [json.loads(_json(payload)) for payload in payloads]
    ids = {payload["chunk_id"] for payload in payloads}
    if len(ids) != len(payloads):
        raise IndexingError("Duplicate chunk IDs in the project snapshot.")

    staging = None
    if not _matches(qdrant, previous, fingerprint, ids):
        staging = f"{prefix}_g{fingerprint[:24]}_{uuid4().hex[:12]}"
        qdrant.create(staging, embedder.dimension, metadata)
        lexicon = {term: index for index, term in enumerate(vocabulary)}
        for start in range(0, len(payloads), _BATCH):
            end = start + _BATCH
            vectors = _dense_vectors(embedder, search_texts[start:end])
            qdrant.upsert(staging, [
                {"id": payload["chunk_id"], "payload": payload,
                 "vector": {"dense": list(vector), "bm25": _sparse(terms, lexicon, avgdl)}}
                for payload, vector, terms in zip(payloads[start:end], vectors, term_counts[start:end], strict=True)
            ])
        if qdrant.point_ids(staging) != ids:
            raise IndexingError("Uploaded point IDs do not match the project snapshot.")

    lock_key = int.from_bytes(hashlib.sha256(alias.encode()).digest()[:8], signed=True)
    with primary.connect().execution_options(isolation_level="READ COMMITTED") as conn, conn.begin():
        if not conn.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": lock_key}):
            raise IndexingError("Another process is publishing this project. Retry.")
        active = qdrant.active_collection(alias)
        if active != previous:
            raise IndexingError("The project's active generation changed while building. Retry.")
        if list_indexable_versions(conn, project_id) != snapshot:
            raise IndexingError("Project eligibility changed while building. Retry.")
        if staging is not None:
            qdrant.activate(alias, active, staging)
    return IndexResult(project_id, staging or previous, len(ids), staging is not None)


def _matches(qdrant: Qdrant, collection: str | None, fingerprint: str, ids: set[str]) -> bool:
    return (collection is not None and qdrant.metadata(collection).get("fingerprint") == fingerprint
            and qdrant.point_ids(collection) == ids)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", required=True, type=UUID)
    args = parser.parse_args(argv)
    settings = Settings(_env_file=None)
    try:
        qdrant_url = service_url(os.environ["REFERENCE_QDRANT_URL"])
        embedding_url = service_url(os.environ["REFERENCE_EMBEDDING_URL"])
        primary = create_registry_engine(settings.reference_database_url.get_secret_value(), role=RUNTIME_ROLE)
    except (KeyError, ValueError, httpx.InvalidURL):
        raise SystemExit("Set the runtime database, Qdrant and embedding configuration in the process environment.") from None

    qdrant_key = os.getenv("REFERENCE_QDRANT_API_KEY")
    embedding_key = os.getenv("REFERENCE_EMBEDDING_API_KEY")
    try:
        verify_runtime_role(primary)
        with (
            httpx.Client(base_url=qdrant_url, headers={"api-key": qdrant_key} if qdrant_key else {},
                         timeout=30, trust_env=False) as qdrant_client,
            httpx.Client(base_url=embedding_url, headers={"Authorization": f"Bearer {embedding_key}"} if embedding_key else {},
                         timeout=120, trust_env=False) as embedding_client,
        ):
            qdrant = Qdrant(qdrant_client)
            qdrant.verify_version()
            embedder = configured_embeddings(embedding_client, settings)
            result = reconcile_project(primary, LocalOriginalStorage(settings.reference_storage_dir), settings,
                                       qdrant, args.project_id, embedder)
    except (IndexingError, QdrantError, DocumentError) as exc:
        raise SystemExit(str(exc)) from None
    except (SQLAlchemyError, RuntimeError, ValueError):
        raise SystemExit("Index reconciliation failed. Check the runtime database and service configuration.") from None
    finally:
        primary.dispose()
    print(_json(asdict(result)))


if __name__ == "__main__":
    main()
