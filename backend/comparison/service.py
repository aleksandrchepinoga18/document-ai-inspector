"""Verify DOCX claims with Hybrid Retrieval and fresh PostgreSQL admission."""

from dataclasses import dataclass, replace
from uuid import UUID

from sqlalchemy.engine import Engine

from backend.comparison.catalog import Manifest, Requirement, load_manifest
from backend.comparison.evidence import Claim, input_claim
from backend.comparison.matching import Binding, label_key, locates_claim, matching_claims
from backend.comparison.normalization import Value, normalize_value
from backend.comparison.rules import Status, evaluate
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.extraction.schemas import ExtractionResult
from backend.extraction.sources import load_sources
from backend.references.database import registry_sessions
from backend.references.models import DocumentVersion
from backend.references.service import Identity, trusted_subject
from backend.references.storage import OriginalStorage, sha256
from backend.retrieval.indexer import Embeddings
from backend.retrieval.policy import (
    EligibleVersion, RetrievalCriteria, VersionRevision, check_eligible_versions, has_project_grant,
    list_eligible_versions,
)
from backend.retrieval.qdrant import Qdrant
from backend.retrieval.search import SearchHit, search_references


_INAPPLICABLE = {"не применимо", "не применяется", "not applicable"}
_EMPTY_VALUES = {"-", "–", "—"}


@dataclass(frozen=True)
class ReferenceEvidence:
    version: EligibleVersion
    claim: Claim
    normalized: Value | None
    rule: str | None


@dataclass(frozen=True)
class ComparisonResult:
    input_sha256: str
    name: str
    raw_value: str | None
    claim: Claim | None
    normalized: Value | None
    status: Status
    reason: str
    rule: str | None
    references: tuple[ReferenceEvidence, ...]
    requirement_id: UUID | None = None
    manifest_revision: int | None = None
    extraction_incomplete: bool = False
    input_evidence: tuple[Claim, ...] = ()


@dataclass(frozen=True)
class ComparisonReport:
    criteria: RetrievalCriteria
    manifest: Manifest | None
    versions: frozenset[EligibleVersion]
    results: tuple[ComparisonResult, ...]
    status: Status
    complete: bool

    def __iter__(self):
        return iter(self.results)


@dataclass(frozen=True)
class _Observation:
    claim: Claim | None = None
    value: Value | None = None
    reason: str | None = None
    incomplete: bool = False
    evidence: tuple[Claim, ...] = ()


def _snapshot_changed() -> DocumentError:
    return DocumentError("comparison_reference_snapshot_changed", "Допуск или версия эталона изменились.", 409)


def revalidate_references(
    primary: Engine, identity: Identity | None, criteria: RetrievalCriteria,
    references: tuple[ReferenceEvidence, ...],
) -> None:
    """Recheck saved evidence immediately before display or reuse.

    The check applies to its SQL statement snapshot. A later revocation can
    still race with a consumer, so repeat the check on each subsequent use.
    """
    expected = {reference.version for reference in references}
    pairs = {VersionRevision(v.version_id, v.policy_revision) for v in expected}
    if set(check_eligible_versions(primary, identity, criteria, pairs)) != expected:
        raise _snapshot_changed()


def _admitted(primary, identity, criteria):
    eligible = list_eligible_versions(primary, identity, criteria)
    if not eligible and not has_project_grant(primary, identity, criteria.project_id):
        raise DocumentError("reference_access_denied", "Недостаточно прав для сравнения по проекту.", 403)
    return eligible


def _snapshot(primary: Engine, identity: Identity | None, criteria: RetrievalCriteria):
    with primary.connect().execution_options(isolation_level="REPEATABLE READ") as connection, connection.begin():
        admitted = _admitted(connection, identity, criteria)
        manifest = load_manifest(connection, criteria, identity)
        if manifest and manifest.profile and identity.organization_id != manifest.profile.organization_id:
            raise DocumentError("reference_access_denied", "Недостаточно прав для этого профиля.", 403)
        return admitted, manifest


def _manifest_versions(manifest: Manifest, eligible) -> frozenset[EligibleVersion]:
    expected = frozenset().union(*(requirement.version_ids for requirement in manifest.requirements))
    return frozenset(version for version in eligible if version.version_id in expected)


def revalidate_comparison(primary: Engine, identity: Identity | None, report: ComparisonReport) -> None:
    """Revalidate a server-stored verdict, including requirements without citations."""
    trusted_subject(identity, write=False)
    eligible, current = _snapshot(primary, identity, report.criteria)
    if (report.manifest is None or current != report.manifest
            or _manifest_versions(report.manifest, eligible) != report.versions):
        raise _snapshot_changed()


def _original(primary, storage, settings, version):
    with registry_sessions(primary)() as session:
        record = session.get(DocumentVersion, version.version_id)
        if (record is None or record.status != "approved" or record.document_id != version.document_id
                or record.version_number != version.revision or record.sha256 != version.source_hash):
            raise _snapshot_changed()
        data = storage.read(record.storage_key, record.sha256, record.size_bytes)
        if len(data) != record.size_bytes or sha256(data) != record.sha256:
            raise DocumentError("reference_integrity", "Размер или хеш оригинала не совпадает.", 500)
    return {source.id: source for source in load_sources(data, settings, "ooxml")[0]}


def _reference_rule(claim, requirement, version):
    if requirement.specification is None and label_key(claim.raw_value).casefold() in _INAPPLICABLE:
        return ReferenceEvidence(version, claim, None, "explicit_not_applicable")
    value = _normalize(claim.raw_value, requirement)
    if requirement.specification and value != requirement.specification.declared():
        value = None
    return ReferenceEvidence(version, claim, value, value.rule if value else None)


def _normalize(raw: str, requirement: Requirement):
    if requirement.specification:
        return requirement.specification.parse(raw)
    return normalize_value(raw, requirement.kind)


def _locates(hit: SearchHit, reference: ReferenceEvidence) -> bool:
    version = reference.version
    return (hit.chunk.version_id == version.version_id and hit.chunk.document_id == version.document_id
            and hit.chunk.source_hash == version.source_hash and hit.policy_revision == version.policy_revision
            and hit.revision == version.revision and locates_claim(hit.chunk, reference.claim))


def _decide(
    actual: _Observation, references: list[ReferenceEvidence], hits: tuple[SearchHit, ...], incomplete: bool,
) -> tuple[Status, str, str | None]:
    if not references or not any(_locates(hit, reference) for hit in hits for reference in references):
        return "unknown", actual.reason or "no_grounded_retrieval_candidate", None
    if incomplete or any(reference.rule is None for reference in references):
        return "unknown", actual.reason or "incomplete_or_ambiguous_reference", None
    rules = {(reference.normalized.interval, reference.normalized.identifier) if reference.normalized else None
             for reference in references}
    if len(rules) != 1:
        return "unknown", "conflicting_references", None
    selected = references[0]
    if selected.rule == "explicit_not_applicable":
        return "not_applicable", "explicit_reference_exclusion", selected.rule
    if actual.value is None or selected.normalized is None:
        return "unknown", actual.reason or "unsupported_or_missing_input_value", selected.rule
    status, reason = evaluate(actual.value, selected.normalized)
    return status, reason, selected.rule


def _observe(requirement, extraction, sources, notes) -> _Observation:
    key = label_key(requirement.input_name)
    fields = [field for field in extraction.fields if label_key(field.name) == key]
    grounded = {claim: field.status for field in fields if (claim := input_claim(field, sources)) is not None}
    claims, blocked = matching_claims(sources, requirement.input_name)
    incomplete = extraction.status == "failed" or any(grounded.get(claim) != "verified" for claim in claims)
    if blocked:
        return _Observation(reason="extraction_incomplete", incomplete=True, evidence=claims)
    if claims and all(claim.raw_value in _EMPTY_VALUES for claim in claims):
        return _Observation(claims[0], reason="missing_required_parameter", incomplete=extraction.status == "failed",
                            evidence=claims)
    if fields and not grounded:
        return _Observation(reason="extraction_incomplete", incomplete=True, evidence=claims)
    if not claims:
        if notes:
            return _Observation(reason="extraction_incomplete", incomplete=True)
        return _Observation(reason="missing_required_parameter", incomplete=incomplete)
    values = [_normalize(claim.raw_value, requirement) for claim in claims]
    distinct = {(value.interval, value.identifier) if value else claim.raw_value
                for claim, value in zip(claims, values, strict=True)}
    if len(distinct) != 1:
        return _Observation(reason="extraction_incomplete" if incomplete else "ambiguous_input_claims",
                            incomplete=incomplete, evidence=claims)
    value = values[0]
    reason = None if value else ("extraction_incomplete" if incomplete else "unsupported_or_missing_input_value")
    return _Observation(claims[0], value, reason, incomplete, claims)


def _binding_conflicts(bindings, requirement: Requirement, versions: list[EligibleVersion]) -> bool:
    """Legacy bindings can veto an inconsistent claim of coverage, never establish it."""
    supplied = [binding for binding in bindings if (
        label_key(binding.input_name) == label_key(requirement.input_name)
        and label_key(binding.requirement_name) == label_key(requirement.reference_name)
    )]
    if not supplied or len(versions) != len(requirement.version_ids):
        return False
    return not any(binding.kind == requirement.kind
                   and binding.reference_documents == {version.document_id for version in versions}
                   for binding in supplied)


def compare_document(
    data: bytes, extraction: ExtractionResult, bindings: tuple[Binding, ...], *,
    primary: Engine, storage: OriginalStorage, settings: Settings, qdrant: Qdrant, embedder: Embeddings,
    identity: Identity | None, criteria: RetrievalCriteria,
) -> ComparisonReport:
    """Compare one aggregate per published requirement under a verified identity."""
    trusted_subject(identity, write=False)
    digest = sha256(data)
    if digest != extraction.document_sha256:
        raise DocumentError("comparison_input_hash_mismatch", "Снимок B1 относится к другому DOCX.", 422)
    initial, manifest = _snapshot(primary, identity, criteria)
    if manifest is None:
        names = dict.fromkeys(label_key(item.name) for item in extraction.fields)
        names.update(dict.fromkeys(label_key(binding.input_name) for binding in bindings))
        results = tuple(ComparisonResult(digest, name, None, None, None, "unknown",
                                         "authoritative_requirements_unavailable", None, ())
                        for name in sorted(names) or [""])
        return ComparisonReport(criteria, None, frozenset(), results, "unknown", False)

    original_sources, notes = load_sources(data, settings, "ooxml")
    sources = {source.id: source for source in original_sources}
    originals = {}
    results = []
    for requirement in manifest.requirements:
        actual = _observe(requirement, extraction, sources, notes)
        versions = [version for version in initial if version.version_id in requirement.version_ids]
        references = []
        if _binding_conflicts(bindings, requirement, versions):
            status, reason, rule = "unknown", "incomplete_reference_binding", None
        else:
            result = search_references(primary, storage, settings, qdrant, embedder, identity, criteria,
                                       requirement.reference_name, mode="hybrid_rrf")
            incomplete = ({version.version_id for version in versions} != requirement.version_ids
                          or len({version.document_id for version in versions}) != len(versions))
            for version in versions:
                if version not in originals:
                    originals[version] = _original(primary, storage, settings, version)
                claims, blocked = matching_claims(originals[version], requirement.reference_name)
                incomplete |= blocked or not claims
                references.extend(_reference_rule(item, requirement, version) for item in claims)
            status, reason, rule = _decide(actual, references, result.hits, incomplete)
        results.append(ComparisonResult(
            digest, requirement.input_name, actual.claim.raw_value if actual.claim else None, actual.claim,
            actual.value, status, reason, rule, tuple(references), requirement.id, manifest.revision, actual.incomplete,
            actual.evidence,
        ))

    versions = _manifest_versions(manifest, initial)
    current, current_manifest = _snapshot(primary, identity, criteria)
    if current_manifest != manifest:
        raise _snapshot_changed()
    if _manifest_versions(manifest, current) != versions:
        raise _snapshot_changed()
    if any(result.status == "unknown" and (item.specification is None or item.specification.required)
           for result, item in zip(results, manifest.requirements, strict=True)):
        unfinished = tuple(replace(result, status="unknown", reason="comparison_incomplete")
                           if result.status == "match" else result for result in results)
        return ComparisonReport(criteria, manifest, versions, unfinished, "unknown", False)
    statuses = {result.status for result in results}
    status = next(value for value in ("mismatch", "match", "unknown", "not_applicable") if value in statuses)
    return ComparisonReport(criteria, manifest, versions, tuple(results), status, status != "unknown")
