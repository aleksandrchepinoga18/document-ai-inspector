"""Validate a packet against the active C3.1 publication and its SQL grants."""

import json
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from backend.comparison.catalog import Manifest, load_manifest
from backend.comparison.profiles import Rule
from backend.comparison.rules import Status
from backend.comparison.service import _manifest_versions, _snapshot_changed
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.references.models import DocumentVersion, ReferenceDocument
from backend.references.service import Identity, trusted_subject
from backend.references.storage import OriginalStorage, sha256
from backend.retrieval.policy import EligibleVersion, RetrievalCriteria, has_project_grant, list_eligible_versions
from backend.rule_engine import compile_program, evaluate_program
from backend.rule_engine.contracts import MAX_RULES, Contract, Decision, Evaluation, Fact, Revision, RuleResult
from backend.rule_engine.engine import CompiledProgram
from backend.rule_engine.document_set import (
    MAX_DOCUMENT_BYTES, MAX_DOCUMENTS, MAX_FIELDS_PER_DOCUMENT, DocumentInput, DocumentPin, DocumentSet, DocumentSlot,
    FieldSelection, ObservedConstraint, ObservedScalar, _prepare_set,
)

if TYPE_CHECKING:
    from backend.comparison.validation_storage import ValidationRunStore


_MAPPING_VERSION = 1
_DSL_VERSION = 1
_REPORT_LIMIT = 512 * 1024
_REPORT_CAPACITY = 32
_REPORT_TTL_SECONDS = 900
_ScopeLabel = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150,
                                                pattern=r"^[^\x00]+$")]
_EXPLANATIONS = {
    "same_identifier": "Подтверждённое значение совпадает с опубликованным.",
    "within_allowed_values": "Подтверждённое значение входит в допустимые пределы.",
    "different_identifier": "Подтверждённое значение отличается от опубликованного.",
    "outside_allowed_values": "Подтверждённое значение выходит за допустимые пределы.",
    "incompatible_units_or_values": "Значение и требование нельзя сопоставить по типу или единице.",
    "missing_subject_field": "Поле с опубликованным названием отсутствует в проверяемых документах.",
    "ambiguous_subject_field": "Поле найдено в нескольких проверяемых документах.",
    "unconfirmed_document_facts": "Одно или несколько полей не подтверждены оригиналами. См. unavailable.",
    "validator_error": "Валидатор завершился без результата.",
    "condition_false": "Условие применимости правила не выполнено.",
}


class SelectedDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: UUID
    version_id: UUID


class ValidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    organization_id: UUID
    project_id: UUID
    profile_id: UUID
    profile_revision: Annotated[Revision, Field(strict=True)] | None = None
    authority: Annotated[_ScopeLabel, Field(max_length=100)]
    scope: _ScopeLabel
    documents: Annotated[tuple[SelectedDocument, ...], Field(min_length=1, max_length=MAX_DOCUMENTS)]

    @model_validator(mode="after")
    def distinct_documents(self):
        if (len({item.document_id for item in self.documents}) != len(self.documents)
                or len({item.version_id for item in self.documents}) != len(self.documents)):
            raise ValueError("Select distinct documents and versions.")
        return self


class ReportDocument(Contract):
    pin: DocumentPin
    document_type: str
    purpose: Literal["subject", "reference"]
    policy_revision: int


class RequirementResult(RuleResult):
    input_name: str
    reference_name: str
    specification: Rule
    explanation: str
    subject_evidence: tuple[ObservedScalar, ...]
    reference_evidence: tuple[ObservedConstraint, ...]
    unavailable: dict[str, str]


class ValidationReport(Contract):
    run_id: UUID
    organization_id: UUID
    project_id: UUID
    profile_id: UUID
    profile_revision: int
    authority: str
    scope: str
    mapping_version: Literal[1] = _MAPPING_VERSION
    dsl_schema_version: Literal[1] = _DSL_VERSION
    status: Status
    complete: bool
    documents: dict[str, ReportDocument]
    results: tuple[RequirementResult, ...]


@dataclass(frozen=True)
class _Version:
    admission: EligibleVersion
    document_type: str
    storage_key: str
    size: int

    def pin(self, organization_id: UUID) -> DocumentPin:
        version = self.admission
        return DocumentPin(document_id=version.document_id, version_id=version.version_id,
                           revision=version.revision, source_hash=version.source_hash,
                           organization_id=organization_id, project_id=version.project_id)


@dataclass(frozen=True)
class _Snapshot:
    manifest: Manifest
    versions: dict[UUID, _Version]
    references: frozenset[UUID]


@dataclass(frozen=True)
class _Run:
    owner: str
    request: ValidationRequest
    snapshot: _Snapshot
    report: bytes
    expires: float


def _denied() -> DocumentError:
    return DocumentError("validation_access_denied", "Недостаточно прав для проверки по проекту.", 403)


def _limit() -> DocumentError:
    return DocumentError("validation_limit_exceeded", "Превышен лимит размера или состава проверки.", 422)


def _load_snapshot(primary, identity: Identity, data: ValidationRequest) -> _Snapshot:
    criteria = RetrievalCriteria(data.project_id, data.authority, data.scope)
    reader = nullcontext(primary) if isinstance(primary, Connection) else primary.connect().execution_options(
        isolation_level="REPEATABLE READ",
    )
    with reader as conn, (nullcontext() if isinstance(primary, Connection) else conn.begin()):
        conn.exec_driver_sql("SET LOCAL statement_timeout = '5s'")
        manifest = load_manifest(conn, criteria, identity)
        if manifest is None or manifest.id != data.profile_id or manifest.profile is None:
            if not has_project_grant(conn, identity, data.project_id):
                raise _denied()
            raise DocumentError("validation_profile_unavailable", "Опубликованная ревизия профиля недоступна.", 404)
        if manifest.profile.organization_id != data.organization_id:
            raise _denied()
        if data.profile_revision is not None and manifest.revision != data.profile_revision:
            raise _snapshot_changed()
        if not manifest.requirements or len(manifest.requirements) > MAX_RULES:
            raise _limit()
        references = frozenset().union(*(item.version_ids for item in manifest.requirements))
        subjects = {item.version_id: item.document_id for item in data.documents}
        if references & subjects.keys():
            raise DocumentError("validation_document_role", "Версия уже указана в профиле как эталон.", 422)
        ids = references | subjects.keys()
        if len(ids) > MAX_DOCUMENTS:
            raise _limit()
        admitted = list_eligible_versions(conn, identity, criteria, version_ids=ids)
        versions = {version.version_id: version for version in admitted}
        if (any((version.project_id, version.authority, version.scope) != (data.project_id, data.authority, data.scope)
                for version in admitted)
                or any(version_id not in versions or versions[version_id].document_id != document_id
                       for version_id, document_id in subjects.items())
                or {version.version_id for version in _manifest_versions(manifest, admitted)} != references):
            raise _denied()
        if len({item.document_id for item in versions.values()}) != len(ids):
            raise DocumentError("validation_document_role", "Документ занимает несколько мест в наборе.", 422)
        rows = conn.execute(
            select(DocumentVersion.id, DocumentVersion.document_id, DocumentVersion.version_number,
                   DocumentVersion.sha256, DocumentVersion.storage_key, DocumentVersion.size_bytes,
                   ReferenceDocument.document_type)
            .join(ReferenceDocument, ReferenceDocument.id == DocumentVersion.document_id)
            .where(DocumentVersion.id.in_(ids), DocumentVersion.status == "approved")
        ).all()
        metadata = {}
        for version_id, document_id, revision, digest, key, size, kind in rows:
            admitted_version = versions[version_id]
            if (document_id, revision, digest) != (
                admitted_version.document_id, admitted_version.revision, admitted_version.source_hash,
            ):
                raise _snapshot_changed()
            metadata[version_id] = _Version(admitted_version, kind, key, size)
        if metadata.keys() != ids:
            raise _snapshot_changed()
        if any(item.size <= 0 for item in metadata.values()):
            raise DocumentError("validation_original_invalid", "Происхождение оригинала не подтверждено.", 409)
        if sum(item.size for item in metadata.values()) > MAX_DOCUMENT_BYTES:
            raise _limit()
        return _Snapshot(manifest, metadata, references)


def _compile(manifest: Manifest) -> CompiledProgram:
    rules = []
    for requirement in manifest.requirements:
        if requirement.specification is None:
            raise DocumentError("validation_profile_incompatible", "Формат требований профиля не поддерживается.", 422)
        rules.append({
            "id": str(requirement.id), "validator": "core.compare", "validator_version": 1,
            "inputs": [str(requirement.id)], "parameters": requirement.specification.model_dump(exclude_none=True),
        })
    try:
        return compile_program(json.dumps({
            "schema_version": _DSL_VERSION, "profile_id": str(manifest.id), "profile_revision": manifest.revision,
            "rules": rules,
        }).encode("utf-8"))
    except ValueError:
        raise DocumentError("validation_profile_incompatible", "Формат или версия правил профиля не поддерживается.",
                            422) from None


def _read_original(storage: OriginalStorage, version: _Version) -> bytes:
    digest = version.admission.source_hash
    try:
        original = storage.read(version.storage_key, digest, version.size)
    except DocumentError as exc:
        if exc.code != "reference_integrity":
            raise
        raise DocumentError("validation_original_invalid", "Происхождение оригинала не подтверждено.", 409) from None
    if len(original) != version.size or sha256(original) != digest:
        raise DocumentError("validation_original_invalid", "Происхождение оригинала не подтверждено.", 409)
    return original


def _document_set(snapshot: _Snapshot, data: ValidationRequest, storage: OriginalStorage):
    slots, reports = [], {}
    for index, (version_id, version) in enumerate(sorted(snapshot.versions.items())):
        alias = f"d{index}"
        is_reference = version_id in snapshot.references
        purpose = "reference" if is_reference else "subject"
        pin = version.pin(data.organization_id)
        fields = tuple(
            FieldSelection(name=f"f{position}", label=item.reference_name if is_reference else item.input_name,
                           data_type=item.specification.data_type)
            for position, item in enumerate(snapshot.manifest.requirements)
            if not is_reference or version_id in item.version_ids
        )
        if len(fields) > MAX_FIELDS_PER_DOCUMENT:
            raise _limit()
        original = _read_original(storage, version)
        slots.append(DocumentSlot(alias=alias, purpose=purpose, document_type=version.document_type,
                                  role=purpose, expected=pin, document=DocumentInput(pin=pin, original=original),
                                  fields=fields))
        reports[alias] = ReportDocument(pin=pin, document_type=version.document_type, purpose=purpose,
                                        policy_revision=version.admission.policy_revision)
    return DocumentSet(organization_id=data.organization_id, project_id=data.project_id, slots=tuple(slots)), reports


@dataclass(frozen=True)
class _Observation:
    subjects: tuple[ObservedScalar, ...]
    references: tuple[ObservedConstraint, ...]
    issues: dict[str, str]
    reason: str | None


@dataclass(frozen=True)
class _Evidence:
    documents: dict[str, ReportDocument]
    inputs: dict[str, object]
    observations: tuple[_Observation, ...]


def _extract_evidence(snapshot: _Snapshot, data: ValidationRequest, storage: OriginalStorage,
                      settings: Settings) -> _Evidence:
    try:
        document_set, documents = _document_set(snapshot, data, storage)
        admitted = frozenset(slot.expected for slot in document_set.slots if slot.purpose == "reference")
        facts, unavailable = _prepare_set(document_set, settings, admitted, catalog=True)
    except ValueError:
        raise _limit() from None
    inputs, observations = {}, []
    for position, requirement in enumerate(snapshot.manifest.requirements):
        subject_evidence, reference_evidence, issues = [], [], {}
        declared = requirement.specification.declared()
        for slot in document_set.slots:
            if slot.purpose == "reference" and slot.expected.version_id not in requirement.version_ids:
                continue
            path = f"{slot.alias}.f{position}"
            fact = facts.get(path)
            expected_type = ObservedScalar if slot.purpose == "subject" else ObservedConstraint
            if fact is not None and (not isinstance(fact, expected_type) or fact.pin != slot.expected):
                issues[slot.alias] = "evidence_provenance_mismatch"
            elif isinstance(fact, ObservedScalar):
                subject_evidence.append(fact)
            elif isinstance(fact, ObservedConstraint):
                reference_evidence.append(fact)
                if fact.normalized != declared:
                    issues[slot.alias] = "reference_disagrees_with_publication"
            elif unavailable.get(path) != "field_absent" or slot.purpose == "reference":
                issues[slot.alias] = unavailable.get(path, unavailable.get(f"{slot.alias}.__document", "missing_fact"))
        if issues:
            reason = "unconfirmed_document_facts"
        elif len(subject_evidence) != 1:
            reason = "ambiguous_subject_field" if subject_evidence else "missing_subject_field"
        else:
            reason = None
            observation = subject_evidence[0]
            inputs[str(requirement.id)] = Fact(data_type=observation.data_type, value=observation.value,
                                               unit=observation.unit).model_dump()
        observations.append(_Observation(tuple(subject_evidence), tuple(reference_evidence), issues, reason))
    return _Evidence(documents, inputs, tuple(observations))


def _resolve_uncertainty(manifest: Manifest, evidence: _Evidence,
                         evaluation: Evaluation) -> tuple[RequirementResult, ...]:
    results = []
    for item, requirement, observed in zip(evaluation.results, manifest.requirements, evidence.observations, strict=True):
        decision = Decision(status="unknown", reason=observed.reason) if observed.reason else item.decision
        results.append(RequirementResult(rule_id=item.rule_id, validator=item.validator,
                                         validator_version=item.validator_version, decision=decision,
                                         input_name=requirement.input_name, reference_name=requirement.reference_name,
                                         specification=requirement.specification,
                                         explanation=_EXPLANATIONS.get(decision.reason, "Условие правила не подтверждено."),
                                         subject_evidence=observed.subjects,
                                         reference_evidence=observed.references, unavailable=observed.issues))
    return tuple(results)


def _build_report(data: ValidationRequest, run_id: UUID, profile_revision: int,
                  documents: dict[str, ReportDocument], results: tuple[RequirementResult, ...]) -> ValidationReport:
    statuses = {item.decision.status for item in results}
    complete = not any(item.decision.status == "unknown" and item.specification.required for item in results)
    if "mismatch" in statuses:
        status = "mismatch"
    elif not complete:
        status = "unknown"
    else:
        status = next(value for value in ("match", "unknown", "not_applicable") if value in statuses)
    return ValidationReport(run_id=run_id, organization_id=data.organization_id, project_id=data.project_id,
                            profile_id=data.profile_id, profile_revision=profile_revision,
                            authority=data.authority, scope=data.scope, status=status,
                            complete=complete and status != "unknown", documents=documents, results=results)


def _evaluate(snapshot: _Snapshot, data: ValidationRequest, storage: OriginalStorage,
              settings: Settings, run_id: UUID) -> ValidationReport:
    program = _compile(snapshot.manifest)
    evidence = _extract_evidence(snapshot, data, storage, settings)
    evaluation = evaluate_program(program, evidence.inputs)
    results = _resolve_uncertainty(snapshot.manifest, evidence, evaluation)
    return _build_report(data, run_id, evaluation.profile_revision, evidence.documents, results)


def _serialize_report(report: ValidationReport) -> bytes:
    body = report.model_dump_json().encode("utf-8")
    if len(body) > _REPORT_LIMIT:
        raise _limit()
    return body


def _validation_subject(actor: Identity | None, data: ValidationRequest) -> str:
    subject = trusted_subject(actor, write=False)
    if actor is None or actor.organization_id != data.organization_id:
        raise _denied()
    return subject


def _current_snapshot(primary, actor: Identity, data: ValidationRequest) -> _Snapshot:
    try:
        return _load_snapshot(primary, actor, data)
    except DocumentError as exc:
        if exc.status_code in {403, 404, 409, 422}:
            raise _snapshot_changed() from None
        raise


def _verify_originals(storage: OriginalStorage, snapshot: _Snapshot) -> None:
    for version in snapshot.versions.values():
        _read_original(storage, version)


class ValidationService:
    """Validate documents and check fresh admission on every report delivery."""

    def __init__(self, primary, storage: OriginalStorage, settings: Settings, *,
                 report_store: "ValidationRunStore | None" = None):
        self.primary = primary
        self.storage = storage
        self.settings = settings
        self.report_store = report_store
        self._active = BoundedSemaphore(2)
        self._lock = Lock()
        self._runs: OrderedDict[UUID, _Run] = OrderedDict()

    def _recheck(self, actor: Identity, data: ValidationRequest, expected: _Snapshot) -> None:
        if _current_snapshot(self.primary, actor, data) != expected:
            raise _snapshot_changed()

    def _verify_originals(self, snapshot: _Snapshot) -> None:
        _verify_originals(self.storage, snapshot)

    def start(self, actor: Identity | None, data: ValidationRequest) -> bytes:
        subject = _validation_subject(actor, data)
        if not self._active.acquire(blocking=False):
            raise DocumentError("validation_busy", "Достигнут лимит одновременных проверок.", 503)
        try:
            initial = _load_snapshot(self.primary, actor, data)
            run_id = uuid4()
            if self.report_store is not None:
                self.report_store.begin(run_id, actor, data, initial)
                try:
                    report = _evaluate(initial, data, self.storage, self.settings, run_id)
                    return self.report_store.complete(run_id, actor, data, initial, report)
                except Exception:
                    try:
                        self.report_store.fail(run_id, actor, data, initial)
                    except (DocumentError, SQLAlchemyError):
                        # The original failure is authoritative. Cleanup can close an abandoned attempt.
                        pass
                    raise
            report = _serialize_report(_evaluate(initial, data, self.storage, self.settings, run_id))
            self._verify_originals(initial)
            self._recheck(actor, data, initial)
            with self._lock:
                now = monotonic()
                while self._runs and next(iter(self._runs.values())).expires <= now:
                    self._runs.popitem(last=False)
                while len(self._runs) >= _REPORT_CAPACITY:
                    self._runs.popitem(last=False)
                self._runs[run_id] = _Run(subject, data, initial, report, now + _REPORT_TTL_SECONDS)
            return report
        finally:
            self._active.release()

    def get(self, actor: Identity | None, run_id: UUID) -> bytes:
        if self.report_store is not None:
            return self.report_store.read(run_id, actor)
        subject = trusted_subject(actor, write=False)
        with self._lock:
            run = self._runs.get(run_id)
            if run is not None and monotonic() >= run.expires:
                del self._runs[run_id]
                run = None
        if (run is None or run.owner != subject
                or actor.organization_id != run.request.organization_id):
            raise DocumentError("validation_run_unavailable", "Отчёт проверки недоступен.", 404)
        self._recheck(actor, run.request, run.snapshot)
        self._verify_originals(run.snapshot)
        self._recheck(actor, run.request, run.snapshot)
        return run.report
