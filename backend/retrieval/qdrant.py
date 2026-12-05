"""Qdrant REST operations for private, immutable index generations."""

import re
from collections.abc import Sequence

import httpx


class QdrantError(RuntimeError):
    pass


def service_url(value: str) -> str:
    url = httpx.URL(value)
    local_http = url.scheme == "http" and url.host in {"localhost", "127.0.0.1", "::1"}
    if not url.host or not (local_http or url.scheme == "https") or url.userinfo or url.query or url.fragment:
        raise ValueError("Use a loopback HTTP or HTTPS service URL without credentials, query, or fragment.")
    return str(url).rstrip("/") + "/"


class Qdrant:
    allows_test_embeddings = False

    def __init__(self, client: httpx.Client):
        self.client = client

    def _request(self, method: str, path: str, **kwargs):
        try:
            response = self.client.request(method, path, **kwargs)
            response.raise_for_status()
            body = response.json()
            if body["status"] != "ok":
                raise ValueError("Qdrant operation did not succeed")
            return body["result"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise QdrantError(f"Qdrant {method} {path} failed.") from None

    def verify_version(self) -> None:
        try:
            response = self.client.get("")
            response.raise_for_status()
            match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", response.json()["version"])
            if match and (1, 16, 0) <= tuple(map(int, match.groups())) < (2, 0, 0):
                return
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            pass
        raise QdrantError("Indexing requires Qdrant 1.16 or newer in the 1.x series.")

    def active_collection(self, alias: str) -> str | None:
        aliases = self._request("GET", "aliases")["aliases"]
        return next((entry["collection_name"] for entry in aliases if entry["alias_name"] == alias), None)

    def metadata(self, collection: str) -> dict:
        return self.collection_config(collection).get("metadata") or {}

    def collection_config(self, collection: str) -> dict:
        return self._request("GET", f"collections/{collection}")["config"]

    def query(self, collection: str, vector_name: str, vector, filters: dict, limit: int) -> list[dict]:
        result = self._request("POST", f"collections/{collection}/points/query", json={
            "using": vector_name, "query": vector, "filter": filters,
            "limit": limit, "with_vector": False,
            "with_payload": [
                "chunk_id", "document_id", "version_id", "project_id", "status", "policy_revision",
                "authority", "scope", "revision", "source_hash", "eligibility_key",
            ],
        })
        if not isinstance(result, dict) or not isinstance(result.get("points"), list) or len(result["points"]) > limit:
            raise QdrantError("Invalid Qdrant search response.")
        return result["points"]

    def create(self, collection: str, dimension: int, metadata: dict) -> None:
        result = self._request("PUT", f"collections/{collection}", json={
            "vectors": {"dense": {"size": dimension, "distance": "Cosine"}},
            "sparse_vectors": {"bm25": {"modifier": "idf"}},
            "shard_number": 1,
            "metadata": metadata,
        })
        if result is not True:
            raise QdrantError("Collection creation was not confirmed.")
        for field in ("document_id", "version_id", "project_id", "status", "authority", "scope",
                      "eligibility_key", "revision", "exact_terms"):
            result = self._request("PUT", f"collections/{collection}/index", params={"wait": "true"},
                                   json={"field_name": field, "field_schema": "keyword"})
            if result["status"] != "completed":
                raise QdrantError("Payload indexing was not confirmed.")

    def upsert(self, collection: str, points: Sequence[dict]) -> None:
        result = self._request("PUT", f"collections/{collection}/points",
                               params={"wait": "true"}, json={"points": points})
        if result["status"] != "completed":
            raise QdrantError("Point upload was not confirmed.")

    def point_ids(self, collection: str) -> set[str]:
        ids = set()
        offset = None
        while True:
            page = self._request("POST", f"collections/{collection}/points/scroll", json={
                "limit": 256, "offset": offset, "with_payload": False, "with_vector": False,
            })
            ids.update(str(point["id"]) for point in page["points"])
            next_offset = page["next_page_offset"]
            if next_offset is None:
                return ids
            if next_offset == offset:
                raise QdrantError("Qdrant scroll did not advance.")
            offset = next_offset

    def activate(self, alias: str, previous: str | None, collection: str) -> None:
        actions = [{"delete_alias": {"alias_name": alias}}] if previous is not None else []
        actions.append({"create_alias": {"collection_name": collection, "alias_name": alias}})
        try:
            if self._request("POST", "collections/aliases", json={"actions": actions}) is True:
                return
        except QdrantError:
            pass
        # A lost response can follow a committed alias change. Never delete or
        # roll back either collection in that case.
        if self.active_collection(alias) != collection:
            raise QdrantError("Alias change was not confirmed.")
