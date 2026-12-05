"""Reference search over the configured private retrieval services."""

from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from backend.api.references import Actor
from backend.documents.errors import DocumentError
from backend.references.service import trusted_subject
from backend.retrieval.indexer import IndexingError, configured_embeddings
from backend.retrieval.policy import RetrievalCriteria
from backend.retrieval.qdrant import Qdrant, service_url
from backend.retrieval.search import SearchMode, SearchResult, search_references


router = APIRouter(tags=["reference-search"])


class ReferenceQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: UUID
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    authority: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    scope: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]
    revision: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] | None = None
    mode: SearchMode = "hybrid_rrf"
    top_k: int = Field(default=20, ge=1, le=100)


def retrieval_services(request: Request, identity: Actor):
    trusted_subject(identity, write=False)
    settings = request.app.state.settings
    try:
        qdrant_url = service_url(settings.reference_qdrant_url)
        embedding_url = service_url(settings.reference_embedding_url)
    except (ValueError, httpx.InvalidURL):
        raise DocumentError("reference_search_unavailable", "Поиск по эталонам временно недоступен.", 503) from None
    qdrant_key = settings.reference_qdrant_api_key.get_secret_value()
    embedding_key = settings.reference_embedding_api_key.get_secret_value()
    with (
        httpx.Client(base_url=qdrant_url, headers={"api-key": qdrant_key} if qdrant_key else {},
                     timeout=30, trust_env=False) as qdrant_client,
        httpx.Client(base_url=embedding_url, headers={"Authorization": f"Bearer {embedding_key}"} if embedding_key else {},
                     timeout=120, trust_env=False) as embedding_client,
    ):
        try:
            embedder = configured_embeddings(embedding_client, settings)
        except (IndexingError, ValueError):
            raise DocumentError("reference_search_unavailable", "Поиск по эталонам временно недоступен.", 503) from None
        yield Qdrant(qdrant_client), embedder


@router.post("/reference-search", response_model=SearchResult)
def search(request: Request, query: ReferenceQuery, identity: Actor,
           services: Annotated[tuple, Depends(retrieval_services)]) -> SearchResult:
    qdrant, embedder = services
    return search_references(
        request.app.state.reference_primary,
        request.app.state.reference_registry.storage,
        request.app.state.settings,
        qdrant, embedder, identity, RetrievalCriteria(query.project_id, query.authority, query.scope, query.revision),
        query.query, mode=query.mode, top_k=query.top_k,
    )
