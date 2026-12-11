"""In-memory synthetic documents: no fixtures containing user data."""

import io
import zipfile

import pytest

from samples.generate import build_document


@pytest.fixture
def valid_docx():
    return build_document("valid")


@pytest.fixture
def llm_settings():
    from backend.core.config import Settings
    return Settings(
        _env_file=None, ollama_base_url="http://127.0.0.1:11434/v1", ollama_model="synthetic-local",
        ollama_api_key="fake-local-key", vllm_base_url="http://127.0.0.1:8001/v1",
        vllm_model="synthetic-vllm", vllm_api_key="fake-vllm-key",
        yandex_base_url="https://ai.api.cloud.yandex.net/v1", yandex_folder_id="synthetic-folder",
        yandex_model="gpt://{folder_id}/synthetic-model/latest", yandex_api_key="fake-cloud-key-not-real",
        llm_max_retries=0,
    )


@pytest.fixture
def index_services():
    """Test-only vectors and Qdrant REST state, with injectable upload faults."""
    import json
    from types import SimpleNamespace

    import httpx

    from backend.retrieval.qdrant import Qdrant

    collections, aliases = {}, {}
    state = SimpleNamespace(collections=collections, aliases=aliases, upload=None, query=None, queries=[])

    def handle(request):
        path = request.url.path.strip("/").split("/")
        method = request.method
        data = json.loads(request.content) if request.content else {}
        if path == [""]:
            return httpx.Response(200, json={"version": "1.16.0"})
        if path == ["aliases"]:
            result = {"aliases": [{"alias_name": name, "collection_name": collection}
                                  for name, collection in aliases.items()]}
        elif path == ["collections", "aliases"]:
            for action in data["actions"]:
                if "delete_alias" in action:
                    del aliases[action["delete_alias"]["alias_name"]]
                else:
                    entry = action["create_alias"]
                    aliases[entry["alias_name"]] = entry["collection_name"]
            result = True
        elif path[0] == "collections" and len(path) == 2:
            if method == "PUT":
                collections[path[1]] = {"config": {"metadata": data["metadata"], "params": data}, "points": {}}
                result = True
            else:
                result = collections[path[1]]
        elif path[2:] == ["index"]:
            result = {"status": "completed"}
        elif path[2:] == ["points"] and method == "PUT":
            if state.upload is not None:
                state.upload()
            collections[path[1]]["points"].update((point["id"], point) for point in data["points"])
            result = {"status": "completed"}
        elif path[2:] == ["points", "scroll"]:
            result = {"points": [{"id": pid} for pid in collections[path[1]]["points"]], "next_page_offset": None}
        elif path[2:] == ["points", "query"]:
            state.queries.append((path[1], data))
            if state.query is not None:
                state.query(path[1], data)
            points = []
            for point in collections[path[1]]["points"].values():
                payload = point["payload"]
                if any(payload[f["key"]] not in f["match"].get("any", [f["match"].get("value")])
                       for f in data["filter"]["must"]):
                    continue
                stored = point["vector"][data["using"]]
                if data["using"] == "bm25":
                    terms = set(data["query"]["indices"])
                    score = sum(weight for term, weight in zip(stored["indices"], stored["values"]) if term in terms)
                    if not score:
                        continue
                else:
                    score = sum(a * b for a, b in zip(stored, data["query"]))
                points.append({"id": point["id"], "payload": payload, "score": score})
            result = {"points": sorted(points, key=lambda point: (-point["score"], point["id"]))[:data["limit"]]}
        else:
            raise AssertionError(f"Unexpected Qdrant request: {method} {path}")
        return httpx.Response(200, json={"status": "ok", "result": result})

    class TestQdrant(Qdrant):
        allows_test_embeddings = True

    class TestEmbeddings:
        version = "fixture-v1"
        dimension = 2
        deployment = "fixture-local"
        test_only = True

        def embed(self, texts):
            return [[1.0, float(len(text))] for text in texts]

        def embed_queries(self, texts):
            return self.embed(texts)

    with httpx.Client(base_url="http://127.0.0.1:6333", transport=httpx.MockTransport(handle)) as client:
        state.qdrant = TestQdrant(client)
        state.embedder = TestEmbeddings()
        yield state


@pytest.fixture
def ollama_embedding_settings():
    import os

    from backend.core.config import Settings

    url = os.getenv("REFERENCE_OLLAMA_TEST_URL")
    digest = os.getenv("REFERENCE_OLLAMA_TEST_DIGEST")
    if not url or not digest:
        pytest.skip("Set REFERENCE_OLLAMA_TEST_URL and REFERENCE_OLLAMA_TEST_DIGEST for the installed Nomic model.")
    return Settings(
        _env_file=None, reference_qdrant_url=os.getenv("REFERENCE_QDRANT_TEST_URL", ""),
        reference_qdrant_api_key=os.getenv("REFERENCE_QDRANT_TEST_API_KEY", ""),
        reference_embedding_provider="ollama", reference_embedding_url=url,
        reference_embedding_model=os.getenv("REFERENCE_OLLAMA_TEST_MODEL", "nomic-embed-text:latest"),
        reference_embedding_version=digest, reference_embedding_dimension=768, reference_embedding_context=2048,
    )


def mock_semantic_payload(fragments):
    facts = [f for f in fragments if "Срок исполнения договора" in f.text]
    return {"issues": [{
        "error_type": "contradiction", "severity": "warning",
        "references": [{"element_id": f.element_id, "quote": f.text} for f in facts],
        "explanation": "В разных разделах для одного договора указаны разные сроки исполнения.",
        "suggestion": "Уточните срок исполнения договора вручную.",
    }]}


def mock_chat_completion(content, *, model="synthetic-model", finish_reason="stop"):
    return {
        "id": "chatcmpl-offline-test", "object": "chat.completion", "created": 0, "model": model,
        "choices": [{"index": 0, "finish_reason": finish_reason,
                     "message": {"role": "assistant", "content": content}}],
    }


def rewrite_zip(data: bytes, replacements: dict[str, bytes], omit=()) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(
        output, "w", compression=zipfile.ZIP_DEFLATED,
    ) as target:
        for item in source.infolist():
            if item.filename not in omit and item.filename not in replacements:
                target.writestr(item.filename, source.read(item.filename))
        for name, payload in replacements.items():
            # ZipInfo normalizes OS separators on Windows. Preserve intentionally
            # malicious fixture names so the security tests exercise the same ZIP
            # bytes on both Windows and Linux.
            info = zipfile.ZipInfo(name)
            info.filename = info.orig_filename = name
            info.compress_type = zipfile.ZIP_DEFLATED
            target.writestr(info, payload)
    return output.getvalue()


@pytest.fixture
def packet(monkeypatch):
    """Published-profile packet backed by in-memory DOCX and simulated SQL reads."""
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import MagicMock, Mock
    from uuid import uuid4

    from docx import Document

    from backend.comparison import validation
    from backend.comparison.catalog import Manifest, Requirement
    from backend.comparison.profiles import ProfileInfo, Rule
    from backend.core.config import Settings
    from backend.references.service import Identity
    from backend.references.storage import sha256
    from backend.retrieval.policy import EligibleVersion

    organization, project, profile = uuid4(), uuid4(), uuid4()
    criteria = dict(project_id=project, authority="corp", scope="packet")
    actor = Identity("verified-reader", may_read_references=True, organization_id=organization)
    originals, metadata, admission = {}, {}, {}

    def add(*paragraphs, kind):
        document = Document()
        for text in paragraphs:
            document.add_paragraph(text)
        stream = io.BytesIO()
        document.save(stream)
        body = stream.getvalue()
        digest, version_id, document_id = sha256(body), uuid4(), uuid4()
        key = f"{digest}.docx"
        originals[key] = body
        metadata[version_id] = (version_id, document_id, "v1", digest, key, len(body), kind)
        admission[version_id] = EligibleVersion(
            version_id, 3, document_id=document_id, revision="v1", source_hash=digest,
            valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc), valid_until=None, **criteria,
        )
        return validation.SelectedDocument(document_id=document_id, version_id=version_id)

    primary = MagicMock()
    conn = primary.connect.return_value.execution_options.return_value.__enter__.return_value
    conn.execute.return_value.all.side_effect = lambda: [row for key, row in metadata.items() if key in admission]
    reference = add("Voltage limit: at most 24 V", "Safety class: A1", kind="specification")
    subject = add("Measured voltage: 24000 mV", kind="inspection")
    annex = add("Class: A1", kind="annex")
    rules = (
        Requirement(uuid4(), "Measured voltage", "Voltage limit", "numeric", frozenset({reference.version_id}),
                    Rule(data_type="decimal", operation="maximum", maximum="24", unit="V")),
        Requirement(uuid4(), "Class", "Safety class", "identifier", frozenset({reference.version_id}),
                    Rule(data_type="identifier", operation="exact", expected="A1")),
    )
    manifest = Mock(return_value=Manifest(3, rules, profile, ProfileInfo(
        organization_id=organization, industry="engineering", name="Packet",
    )))
    eligible = Mock(side_effect=lambda _, __, ___, *, version_ids: tuple(
        item for key, item in admission.items() if key in version_ids
    ))
    grant = Mock(return_value=True)
    monkeypatch.setattr(validation, "load_manifest", manifest)
    monkeypatch.setattr(validation, "list_eligible_versions", eligible)
    monkeypatch.setattr(validation, "has_project_grant", grant)
    storage = Mock()
    storage.read.side_effect = lambda key, *_: originals[key]
    settings = Settings(_env_file=None, reference_database_url="")
    service = validation.ValidationService(primary, storage, settings)
    request = validation.ValidationRequest(organization_id=organization, profile_id=profile,
                                           documents=(subject, annex), **criteria)
    return SimpleNamespace(service=service, actor=actor, request=request, manifest=manifest, primary=primary,
                           conn=conn, eligible=eligible, grant=grant, storage=storage, reference=reference,
                           subject=subject, annex=annex, metadata=metadata, admission=admission,
                           originals=originals, add=add, settings=settings)
