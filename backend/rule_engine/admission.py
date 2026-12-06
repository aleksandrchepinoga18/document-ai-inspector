"""Adapter from the protected C3.1 catalog to reference document facts."""

from backend.comparison.service import _manifest_versions, _snapshot, _snapshot_changed
from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.references.service import trusted_subject
from backend.rule_engine.document_set import DocumentEvaluation, DocumentPin, DocumentSet, _evaluate_set
from backend.rule_engine.engine import CompiledProgram


def evaluate_authorized_set(primary, identity, criteria, program: CompiledProgram, document_set: DocumentSet,
                            settings: Settings) -> DocumentEvaluation:
    """Evaluate one server-prepared program against the same published snapshot at both boundaries."""
    trusted_subject(identity, write=False)
    if criteria.project_id != document_set.project_id or identity.organization_id != document_set.organization_id:
        raise DocumentError("reference_access_denied", "Документы не входят в область доступа.", 403)
    eligible, manifest = _snapshot(primary, identity, criteria)
    if (manifest is None or manifest.profile is None
            or manifest.profile.organization_id != document_set.organization_id):
        raise DocumentError("reference_access_denied", "Опубликованные эталоны недоступны.", 403)
    if str(manifest.id) != program.profile_id or manifest.revision != program.profile_revision:
        raise _snapshot_changed()
    reference_ids = frozenset().union(*(item.version_ids for item in manifest.requirements))
    if any(slot.purpose == "subject" and slot.expected.version_id in reference_ids for slot in document_set.slots):
        raise DocumentError("reference_access_denied", "Эталон должен быть отмечен как эталон.", 403)
    authorized = _manifest_versions(manifest, eligible)
    pins = frozenset(DocumentPin(
        document_id=version.document_id, version_id=version.version_id, revision=version.revision,
        source_hash=version.source_hash, organization_id=document_set.organization_id, project_id=criteria.project_id,
    ) for version in authorized)
    result = _evaluate_set(program, document_set, settings, pins, reference_ids)
    current, current_manifest = _snapshot(primary, identity, criteria)
    if current_manifest != manifest or _manifest_versions(manifest, current) != authorized:
        raise _snapshot_changed()
    return result
