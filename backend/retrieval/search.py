"""Project-scoped hybrid retrieval with final PostgreSQL admission."""

import math
import re
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Literal
from uuid import UUID

from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.references.database import registry_sessions
from backend.references.models import DocumentVersion
from backend.references.service import Identity, preferred_extraction, trusted_subject
from backend.references.storage import OriginalStorage
from backend.retrieval.chunks import CHUNKER_VERSION, PARSER_VERSION, Chunk, build_chunks
from backend.retrieval.indexer import (
    _B, _INDEX_CONFIG_VERSION, _K1, _TOKENIZER_VERSION, Embeddings, EmbeddingInputTooLong, IndexingError, _dense_vectors, _tokens,
    embedding_signature, vocabulary_digest,
)
from backend.retrieval.policy import (
    EligibleVersion, RetrievalCriteria, VersionRevision, check_eligible_versions, has_project_grant,
    list_eligible_versions,
)
from backend.retrieval.qdrant import Qdrant, QdrantError


SearchMode = Literal["bm25_only", "dense_only", "hybrid_rrf"]
_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class SearchHit:
    chunk: Chunk
    revision: str
    policy_revision: int
    score: float


@dataclass(frozen=True)
class SearchResult:
    collection: str
    mode: SearchMode
    hits: tuple[SearchHit, ...]


def _unavailable() -> DocumentError:
    return DocumentError("reference_search_unavailable", "Поиск по эталонам временно недоступен.", 503)


def _generation(qdrant: Qdrant, project: UUID, embedder: Embeddings) -> tuple[str, dict]:
    prefix = f"reference_chunks_{project.hex}"
    collection = qdrant.active_collection(f"{prefix}_active")
    if collection is None or re.fullmatch(rf"{prefix}_g[0-9a-f]{{24}}_[0-9a-f]{{12}}", collection) is None:
        raise _unavailable()
    try:
        config = qdrant.collection_config(collection)
        params = config["params"]
        manifest = config["metadata"]
        dense = params["vectors"]["dense"]
        sparse = params["sparse_vectors"]["bm25"]
        expected = {
            "project_id": str(project),
            "embedding_version": embedder.version,
            "embedding_dimension": embedder.dimension,
            "embedding_deployment": embedder.deployment,
            "dense_distance": "Cosine",
            "parser_version": PARSER_VERSION,
            "chunker_version": CHUNKER_VERSION,
            "tokenizer_version": _TOKENIZER_VERSION,
            "index_config_version": _INDEX_CONFIG_VERSION,
        }
        fingerprint = manifest["fingerprint"]
        count, signature = manifest["point_count"], manifest["embedding_signature"]
        vocabulary = manifest["vocabulary"]
        bm25 = manifest["bm25"]
        if (any(manifest[key] != value for key, value in expected.items())
                or not _DIGEST.fullmatch(fingerprint) or not collection.startswith(f"{prefix}_g{fingerprint[:24]}_")
                or type(manifest["embedding_dimension"]) is not int or type(dense["size"]) is not int
                or dense["size"] != embedder.dimension or dense["distance"] != "Cosine" or sparse["modifier"] != "idf"
                or type(count) is not int or count < 0
                or not isinstance(vocabulary, list) or not all(isinstance(word, str) and word for word in vocabulary)
                or vocabulary != sorted(set(vocabulary)) or bool(vocabulary) != bool(count)
                or manifest["vocabulary_sha256"] != vocabulary_digest(vocabulary)
                or bm25["k1"] != _K1 or bm25["b"] != _B or bm25["idf"] != "qdrant"
                or type(bm25["avgdl"]) not in (int, float) or not math.isfinite(bm25["avgdl"])
                or (bm25["avgdl"] < 1 if count else bm25["avgdl"] != 0)
                or (not _DIGEST.fullmatch(signature) if count else signature is not None)):
            raise _unavailable()
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise _unavailable() from None
    return collection, manifest


def _eligibility_key(version: EligibleVersion) -> str:
    return f"{version.version_id}:{version.policy_revision}"


def _filters(criteria: RetrievalCriteria, allowed: tuple[EligibleVersion, ...]) -> dict:
    fields = {
        "project_id": str(criteria.project_id), "status": "approved",
        "authority": criteria.authority, "scope": criteria.scope,
    }
    if criteria.revision is not None:
        fields["revision"] = criteria.revision
    return {"must": [
        *({"key": key, "match": {"value": value}} for key, value in fields.items()),
        {"key": "eligibility_key", "match": {"any": sorted(_eligibility_key(version) for version in allowed)}},
    ]}


def _ranked(points: list[dict], allowed: dict[UUID, EligibleVersion]) -> list[tuple[UUID, EligibleVersion, float]]:
    entries = []
    seen = set()
    try:
        for point in points:
            pid = UUID(point["id"])
            payload = point["payload"]
            score = point["score"]
            version = allowed[UUID(payload["version_id"])]
            expected = {
                "chunk_id": str(pid), "document_id": str(version.document_id), "project_id": str(version.project_id),
                "status": "approved", "authority": version.authority, "scope": version.scope,
                "revision": version.revision, "policy_revision": version.policy_revision,
                "source_hash": version.source_hash, "eligibility_key": _eligibility_key(version),
            }
            if (pid in seen or type(score) not in (int, float) or not math.isfinite(score)
                    or type(payload["policy_revision"]) is not int
                    or any(payload[key] != value for key, value in expected.items())):
                raise _unavailable()
            seen.add(pid)
            entries.append((pid, version, score))
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        raise _unavailable() from None
    return sorted(entries, key=lambda entry: (-entry[2], entry[0]))


def _fuse(branches, k: int, weights: tuple[Decimal, Decimal]):
    fractions = tuple(Fraction(weight) for weight in weights)
    total = sum(fractions)
    fused = {}
    for branch, weight in zip(branches, fractions, strict=True):
        # Normalize to mean weight 1 to preserve existing equal-weight API scores.
        weight = 2 * weight / total
        for rank, (pid, version, _) in enumerate(branch, start=1):
            current, score = fused.get(pid, (version, Fraction()))
            if current != version:
                raise _unavailable()
            fused[pid] = version, score + weight / (k + rank)
    return [(pid, version, float(score)) for pid, (version, score) in
            sorted(fused.items(), key=lambda entry: (-entry[1][1], entry[0]))]


def _source_chunks(
    primary: Engine, storage: OriginalStorage, settings: Settings, wanted: dict[EligibleVersion, set[UUID]],
) -> dict[tuple[UUID, UUID], Chunk]:
    chunks = {}
    with registry_sessions(primary)() as session:
        for version, ids in wanted.items():
            record = session.get(DocumentVersion, version.version_id)
            if (record is None or record.status != "approved" or record.document_id != version.document_id
                    or record.sha256 != version.source_hash or record.version_number != version.revision):
                continue
            extraction = preferred_extraction(session, record.id)
            for chunk in build_chunks(record, storage, settings, extraction=extraction):
                if chunk.chunk_id in ids:
                    chunks[(record.id, chunk.chunk_id)] = chunk
    return chunks


def search_references(
    primary: Engine, storage: OriginalStorage, settings: Settings, qdrant: Qdrant, embedder: Embeddings,
    identity: Identity | None, criteria: RetrievalCriteria, query: str, *, mode: SearchMode = "hybrid_rrf", top_k: int = 20,
    version_ids: frozenset[UUID] | None = None,
) -> SearchResult:
    trusted_subject(identity, write=False)
    if not 1 <= top_k <= 100 or mode not in {"bm25_only", "dense_only", "hybrid_rrf"} or not query.strip():
        raise ValueError("Invalid reference search parameters.")
    if embedder.test_only and not qdrant.allows_test_embeddings:
        raise _unavailable()
    try:
        # Membership must be checked before accessing the project's Qdrant namespace.
        if version_ids is None:
            eligible = list_eligible_versions(primary, identity, criteria)
        else:
            eligible = list_eligible_versions(primary, identity, criteria, version_ids=version_ids)
            if {version.version_id for version in eligible} != version_ids:
                raise DocumentError("reference_access_denied", "Published reference access denied.", 403)
            if not eligible:
                return SearchResult("", mode, ())
        if not eligible and not has_project_grant(primary, identity, criteria.project_id):
            raise DocumentError("reference_access_denied", "Недостаточно прав для поиска по проекту.", 403)
        collection, manifest = _generation(qdrant, criteria.project_id, embedder)
        if not eligible or not manifest["point_count"]:
            return SearchResult(collection, mode, ())

        allowed = {version.version_id: version for version in eligible}
        filters = _filters(criteria, eligible)
        # At most 800 distinct candidates for one final SQL check (limit 1000).
        limit = top_k * 4
        lexical, dense = [], []
        if mode != "dense_only":
            words = set(_tokens(query.casefold()))
            indices = [index for index, term in enumerate(manifest["vocabulary"]) if term in words]
            if indices:
                vector = {"indices": indices, "values": [1.0] * len(indices)}
                lexical = _ranked(qdrant.query(collection, "bm25", vector, filters, limit), allowed)
        if mode != "bm25_only":
            if embedding_signature(embedder) != manifest["embedding_signature"]:
                raise _unavailable()
            vector, = _dense_vectors(embedder, [query], query=True)
            dense = _ranked(qdrant.query(collection, "dense", list(vector), filters, limit), allowed)
        if mode == "hybrid_rrf":
            weights = settings.reference_rrf_bm25_weight, settings.reference_rrf_dense_weight
            ranked = _fuse((lexical, dense), settings.reference_rrf_k, weights)
        else:
            ranked = lexical or dense
        if not ranked:
            return SearchResult(collection, mode, ())

        # Qdrant supplies ranking and locators, never text or evidence for the response.
        wanted = {}
        for pid, version, _ in ranked:
            wanted.setdefault(version, set()).add(pid)
        sources = _source_chunks(primary, storage, settings, wanted)
        pairs = {VersionRevision(version.version_id, version.policy_revision) for version in wanted}
        current = set(check_eligible_versions(primary, identity, criteria, pairs))
        if current != set(wanted):
            raise DocumentError("reference_search_snapshot_changed",
                                "Допуск к эталонам изменился во время поиска. Повторите запрос.", 409)
        hits = tuple(SearchHit(sources[(version.version_id, pid)], version.revision, version.policy_revision, score)
                     for pid, version, score in ranked if (version.version_id, pid) in sources)
        return SearchResult(collection, mode, hits[:top_k])
    except EmbeddingInputTooLong:
        raise DocumentError("reference_embedding_input_too_long",
                            "Текст запроса превышает контекст embedding-модели.", 422) from None
    except SQLAlchemyError:
        if version_ids is not None:
            raise
        raise _unavailable() from None
    except (QdrantError, IndexingError):
        raise _unavailable() from None
    except DocumentError as exc:
        if exc.code == "reference_search_snapshot_changed" or exc.status_code in {401, 403, 503}:
            raise
        raise _unavailable() from None
