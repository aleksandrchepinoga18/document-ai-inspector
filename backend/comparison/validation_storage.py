"""Persistence boundary shared by synchronous validation and graph callers."""

import json
from datetime import timezone
from hashlib import sha256
from typing import Protocol
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, OperationalError

from backend.comparison import validation
from backend.comparison.service import _snapshot_changed
from backend.documents.errors import DocumentError
from backend.references.service import Identity, trusted_subject
from backend.references.storage import OriginalStorage


class ValidationRunStore(Protocol):
    def begin(self, run_id: UUID, actor: Identity, data: validation.ValidationRequest,
              snapshot: validation._Snapshot) -> None: ...

    def complete(self, run_id: UUID, actor: Identity, data: validation.ValidationRequest,
                 snapshot: validation._Snapshot, report: validation.ValidationReport) -> bytes: ...

    def fail(self, run_id: UUID, actor: Identity, data: validation.ValidationRequest,
             snapshot: validation._Snapshot) -> None: ...

    def read(self, run_id: UUID, actor: Identity | None) -> bytes: ...


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _pins(data, snapshot):
    documents = {}
    for version_id, version in snapshot.versions.items():
        purpose = "reference" if version_id in snapshot.references else "subject"
        documents[str(version_id)] = validation.ReportDocument(
            pin=version.pin(data.organization_id), document_type=version.document_type,
            purpose=purpose, policy_revision=version.admission.policy_revision,
        )
    return documents


def _snapshot_payload(data, snapshot):
    return {
        "profile_id": str(snapshot.manifest.id),
        "revision": snapshot.manifest.revision,
        "requirements": [{
            "id": str(rule.id), "versions": sorted(map(str, rule.version_ids)),
        } for rule in snapshot.manifest.requirements],
        "documents": {key: pin.model_dump(mode="json") for key, pin in _pins(data, snapshot).items()},
    }


def _fingerprint(data, snapshot, pins):
    # Storage location and policy timestamps are part of snapshot equality. Only their hash is persisted.
    provenance = {
        str(key): {
            "storage_key": version.storage_key, "size": version.size,
            "valid_from": version.admission.valid_from.astimezone(timezone.utc).isoformat(),
            "valid_until": (version.admission.valid_until.astimezone(timezone.utc).isoformat()
                            if version.admission.valid_until else None),
        }
        for key, version in snapshot.versions.items()
    }
    return sha256(_json({
        "version": 1, "request": data.model_dump(mode="json"), "pins": pins, "provenance": provenance,
        "profile": snapshot.manifest.profile.model_dump(mode="json"),
        "rules": [{
            "input": rule.input_name, "reference": rule.reference_name, "kind": rule.kind,
            "specification": rule.specification.model_dump(mode="json"),
        } for rule in snapshot.manifest.requirements],
    }).encode("utf-8")).hexdigest()


def _unavailable():
    return DocumentError("validation_run_unavailable", "Отчёт проверки недоступен.", 404)


def _storage_error():
    return DocumentError("validation_database_failed", "Не удалось подтвердить актуальный допуск.", 503)


def _conflict():
    return DocumentError("validation_run_conflict", "Параметры или состояние проверки изменились.", 409)


def _checked_body(report, run_id, data, snapshot):
    if (report.run_id, report.organization_id, report.project_id, report.profile_id, report.profile_revision,
        report.authority, report.scope) != (
        run_id, data.organization_id, data.project_id, data.profile_id, snapshot.manifest.revision,
        data.authority, data.scope,
    ):
        raise _storage_error()
    actual = {str(item.pin.version_id): item for item in report.documents.values()}
    if len(actual) != len(report.documents) or actual != _pins(data, snapshot):
        raise _storage_error()
    return validation._serialize_report(report)


def _decode_report(body, run_id, data, snapshot):
    try:
        report = validation.ValidationReport.model_validate_json(body)
    except ValidationError:
        raise _storage_error() from None
    return _checked_body(report, run_id, data, snapshot)


def _recoverable(error):
    state = getattr(error.orig, "sqlstate", None)
    return (error.connection_invalidated or state == "40001"
            or isinstance(error, OperationalError) and (state is None or state.startswith("08")))


def _namespace(conn):
    # The search path is set by the deployment, never by the client.
    schema = conn.scalar(text("SELECT pg_catalog.current_schema()"))
    if schema is None:
        raise _storage_error()
    return conn.dialect.identifier_preparer.quote_schema(schema)


def _scope(run_id, actor, data):
    return {"run": run_id, "org": data.organization_id, "owner": validation._validation_subject(actor, data),
            "project": data.project_id}


def _row(conn, namespace, scope):
    return conn.execute(text(f"""
        SELECT * FROM {namespace}.validation_run_read(:run, :org, :owner)
    """), scope).mappings().one_or_none()


def _check_row(row, scope, fingerprint):
    if (row is None or row["project_id"] != scope["project"] or row["fingerprint"] != fingerprint):
        raise _conflict()
    if row["storage_version"] != 1:
        raise _storage_error()


def _finish(conn, namespace, scope, fingerprint, report):
    return conn.scalar(text(f"""
        SELECT {namespace}.validation_run_finish(:run, :org, :project, :owner, :fingerprint, :report)
    """), {**scope, "fingerprint": fingerprint, "report": report})


class PostgresValidationRunStore:
    def __init__(self, primary, storage: OriginalStorage, retention_days: int):
        self.primary = primary
        self.storage = storage
        self.retention_days = retention_days

    def begin(self, run_id, actor, data, snapshot):
        scope, pins = _scope(run_id, actor, data), _snapshot_payload(data, snapshot)
        fingerprint = _fingerprint(data, snapshot, pins)
        with self.primary.begin() as conn:
            conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
            namespace = _namespace(conn)
            conn.execute(text(f"""
                SELECT {namespace}.validation_run_begin(
                    :run, :org, :project, :owner, :profile, :revision,
                    :fingerprint, CAST(:request AS jsonb), CAST(:pins AS jsonb), :days
                )
            """), {**scope, "profile": data.profile_id, "revision": snapshot.manifest.revision,
                   "fingerprint": fingerprint, "request": data.model_dump_json(),
                   "pins": _json(pins), "days": self.retention_days})
            row = _row(conn, namespace, scope)
            _check_row(row, scope, fingerprint)
            if row["status"] == "failed":
                raise _conflict()

    def _complete(self, run_id, actor, data, snapshot, scope, fingerprint, body):
        with self.primary.connect().execution_options(isolation_level="REPEATABLE READ") as conn, conn.begin():
            conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
            namespace = _namespace(conn)
            row = _row(conn, namespace, scope)
            _check_row(row, scope, fingerprint)
            if row["status"] == "failed":
                raise _conflict()
            if validation._current_snapshot(conn, actor, data) != snapshot:
                raise _snapshot_changed()
            if row["status"] == "completed":
                if row["report_json"] is None:
                    raise _unavailable()
                return _decode_report(row["report_json"], run_id, data, snapshot)
            if not _finish(conn, namespace, scope, fingerprint, body.decode("utf-8")):
                raise _conflict()
            return body

    def complete(self, run_id, actor, data, snapshot, report):
        scope = _scope(run_id, actor, data)
        fingerprint = _fingerprint(data, snapshot, _snapshot_payload(data, snapshot))
        body = _checked_body(report, run_id, data, snapshot)
        validation._verify_originals(self.storage, snapshot)
        try:
            saved = self._complete(run_id, actor, data, snapshot, scope, fingerprint, body)
        except DBAPIError as error:
            if not _recoverable(error):
                raise
            # A fresh transaction reads the committed row before any second write.
            saved = self._complete(run_id, actor, data, snapshot, scope, fingerprint, body)
        if validation._current_snapshot(self.primary, actor, data) != snapshot:
            raise _snapshot_changed()
        return saved

    def fail(self, run_id, actor, data, snapshot):
        scope = _scope(run_id, actor, data)
        fingerprint = _fingerprint(data, snapshot, _snapshot_payload(data, snapshot))
        with self.primary.begin() as conn:
            conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
            _finish(conn, _namespace(conn), scope, fingerprint, None)

    def read(self, run_id, actor):
        subject = trusted_subject(actor, write=False)
        with self.primary.connect() as conn:
            conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
            row = _row(conn, _namespace(conn), {"run": run_id, "org": actor.organization_id, "owner": subject})
        if row is None or row["status"] != "completed" or row["report_json"] is None:
            raise _unavailable()
        if row["storage_version"] != 1:
            raise _storage_error()
        try:
            data = validation.ValidationRequest.model_validate_json(row["request_json"])
        except ValidationError:
            raise _storage_error() from None
        if data.organization_id != actor.organization_id or data.project_id != row["project_id"]:
            raise _storage_error()
        snapshot = validation._current_snapshot(self.primary, actor, data)
        if row["fingerprint"] != _fingerprint(data, snapshot, _snapshot_payload(data, snapshot)):
            raise _snapshot_changed()
        validation._verify_originals(self.storage, snapshot)
        if validation._current_snapshot(self.primary, actor, data) != snapshot:
            raise _snapshot_changed()
        return _decode_report(row["report_json"], run_id, data, snapshot)


def cleanup_validation_runs(primary, limit: int = 100) -> tuple[int, int]:
    """Run one bounded maintenance batch using the schema owner's connection."""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Validation cleanup limit must be between 1 and 1000.")
    with primary.begin() as conn:
        conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
        row = conn.execute(text(f"SELECT * FROM {_namespace(conn)}.validation_run_cleanup(:limit)"),
                           {"limit": limit}).one()
        return row.interrupted, row.deleted
