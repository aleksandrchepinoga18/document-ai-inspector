import asyncio
import json
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import Connection
from sqlalchemy.exc import OperationalError

from backend.api.references import verified_identity
from backend.api.validation import router
from backend.comparison import validation as v, validation_storage as persistence
from backend.documents.errors import DocumentError
from backend.main import create_app


@pytest.fixture
def job(packet):
    run_id = uuid4()
    snapshot = v._load_snapshot(packet.primary, packet.actor, packet.request)
    report = v._evaluate(snapshot, packet.request, packet.storage, packet.settings, run_id)
    return run_id, snapshot, report


@pytest.fixture
def store(packet, monkeypatch):
    params = {}
    packet.conn.__class__ = Connection
    packet.primary.begin.return_value.__enter__.return_value = packet.conn
    packet.primary.connect.return_value.__enter__.return_value = packet.conn
    monkeypatch.setattr(persistence, "_namespace", lambda _: "fixture_schema")

    def row(conn, namespace, scope):
        if not params or any(params[key] != scope[key] for key in ("run", "org", "owner")):
            return None
        return params.copy()

    def begin(statement, bindings):
        if "validation_run_begin" in str(statement) and not params:
            params.update(bindings, status="running", storage_version=1, project_id=bindings["project"],
                          request_json=bindings["request"], report_json=None)

    def finish(conn, namespace, scope, fingerprint, report):
        if not params or params["fingerprint"] != fingerprint or params["status"] != "running":
            return False
        params.update(status="completed" if report else "failed", report_json=report)
        return True

    monkeypatch.setattr(persistence, "_row", row)
    monkeypatch.setattr(persistence, "_finish", finish)
    # Keep admission in the real service. The fake connection implements only the SQL adapter calls.
    packet.conn.execute.side_effect = lambda stmt, bindings=None: (
        begin(stmt, bindings) if bindings is not None else packet.conn.execute.return_value
    )
    instance = persistence.PostgresValidationRunStore(packet.primary, packet.storage, 30)
    return instance, params


@pytest.mark.parametrize("status", ["match", "mismatch", "unknown", "not_applicable"])
def test_jsonb_round_trip_preserves_decisions_and_original_anchors(packet, job, status):
    run_id, snapshot, report = job
    first, *rest = report.results
    first = first.model_copy(update={"decision": first.decision.model_copy(update={"status": status})})
    report = report.model_copy(update={"status": status, "results": (first, *rest)})
    reordered = json.dumps(report.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
    restored = persistence._decode_report(reordered, run_id, packet.request, snapshot)
    assert v.ValidationReport.model_validate_json(restored) == report


def test_size_and_report_bindings_are_checked_before_writing(packet, job):
    run_id, snapshot, report = job
    with pytest.raises(DocumentError, match="Превышен") as oversized:
        first, *rest = report.results
        oversized_result = first.model_copy(update={"explanation": "я" * v._REPORT_LIMIT})
        persistence._checked_body(report.model_copy(update={"results": (oversized_result, *rest)}),
                                  run_id, packet.request, snapshot)
    assert oversized.value.code == "validation_limit_exceeded"
    with pytest.raises(DocumentError) as forged:
        persistence._checked_body(report.model_copy(update={"run_id": uuid4()}), run_id, packet.request, snapshot)
    assert forged.value.code == "validation_database_failed"


def test_idempotent_finish_and_conflicting_snapshot(packet, job, store):
    instance, row = store
    run_id, snapshot, report = job
    args = run_id, packet.actor, packet.request, snapshot
    instance.begin(*args)
    assert row["status"] == "running"
    first = instance.complete(*args, report)
    assert row["status"] == "completed"
    first_rule, *rest = report.results
    changed = report.model_copy(update={"results": (first_rule.model_copy(update={"explanation": "Changed"}), *rest)})
    assert instance.complete(*args, changed) == first
    instance.fail(*args)
    assert row["status"] == "completed"
    conflicting = packet.request.model_copy(update={"profile_revision": snapshot.manifest.revision})
    with pytest.raises(DocumentError) as failure:
        instance.begin(run_id, packet.actor, conflicting, snapshot)
    assert failure.value.code == "validation_run_conflict"


def test_ambiguous_commit_observes_completed_row_before_retry(packet, job, store, monkeypatch):
    instance, row = store
    run_id, snapshot, report = job
    args = run_id, packet.actor, packet.request, snapshot
    instance.begin(*args)
    write = persistence._finish
    writes = []

    def commit_then_disconnect(*args):
        writes.append(write(*args))
        raise OperationalError("commit", {}, OSError(), connection_invalidated=True)

    monkeypatch.setattr(persistence, "_finish", commit_then_disconnect)
    assert v.ValidationReport.model_validate_json(instance.complete(*args, report)) == report
    assert row["status"] == "completed" and writes == [True]


def test_aborted_attempt_cannot_be_completed_or_read(packet, job, store):
    instance, row = store
    run_id, snapshot, report = job
    args = run_id, packet.actor, packet.request, snapshot
    instance.begin(*args)
    with pytest.raises(DocumentError) as hidden:
        instance.read(run_id, packet.actor)
    assert hidden.value.status_code == 404
    instance.fail(*args)
    assert row["status"] == "failed" and row["report_json"] is None
    with pytest.raises(DocumentError) as rejected:
        instance.complete(*args, report)
    assert rejected.value.code == "validation_run_conflict"


def test_http_through_store_and_refuses_revoked_snapshot(packet, store):
    instance, _ = store
    baseline = json.loads(packet.service.start(packet.actor, packet.request))
    app = create_app(packet.settings)
    app.state.validation_service = v.ValidationService(packet.primary, packet.storage, packet.settings,
                                                       report_store=instance)
    app.include_router(router)
    app.dependency_overrides[verified_identity] = lambda: packet.actor
    with TestClient(app) as client:
        response = client.post("/v1/validation-runs", json=packet.request.model_dump(mode="json"))
        assert response.status_code == 201 and response.headers["cache-control"] == "no-store"
        report = response.json()
        url = f"/v1/validation-runs/{report['run_id']}"
        assert client.get(url).json() == report
        assert {k: val for k, val in report.items() if k != "run_id"} == {
            k: val for k, val in baseline.items() if k != "run_id"
        }
        app.dependency_overrides[verified_identity] = lambda: replace(packet.actor, organization_id=uuid4())
        assert client.get(url).status_code == 404
        app.dependency_overrides[verified_identity] = lambda: packet.actor
        del packet.admission[packet.reference.version_id]
        assert client.get(url).json()["detail"]["code"] == "comparison_reference_snapshot_changed"


def test_cleanup_rejects_unbounded_batches(packet):
    for rejected in (0, -1, 1001, True):
        with pytest.raises(ValueError):
            persistence.cleanup_validation_runs(packet.primary, rejected)
    packet.primary.begin.assert_not_called()


def test_graph_report_uses_same_persistence_contract(packet, store):
    pytest.importorskip("langgraph.graph")
    from backend.comparison.validation_graph import PublishedValidationGraph

    instance, _ = store
    snapshot = v._load_snapshot(packet.primary, packet.actor, packet.request)
    graph = PublishedValidationGraph(packet.service)
    result = asyncio.run(graph.run(packet.actor, packet.request))
    assert result.status == "completed"
    args = result.run_id, packet.actor, packet.request, snapshot
    instance.begin(*args)
    assert v.ValidationReport.model_validate_json(instance.complete(*args, result.report)) == result.report
