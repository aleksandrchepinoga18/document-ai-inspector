"""Registry transactions and the trusted B1 handoff."""

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import case, select

from backend.core.config import Settings
from backend.documents.errors import DocumentError
from backend.documents.security import validate_docx, validate_upload_metadata
from backend.extraction.service import run_extraction
from backend.references.models import DocumentVersion, ExtractedParameter, Extraction, ParameterEvidence, ReferenceDocument
from backend.references.schemas import DocumentCreate, ExtractionRequest
from backend.references.storage import OriginalStorage, sha256


@dataclass(frozen=True)
class Identity:
    """Provided by the application authentication layer, never by request data."""

    subject: str
    may_manage_references: bool = False
    may_read_references: bool = False
    organization_id: UUID | None = None


def trusted_subject(identity: Identity | None, *, write: bool = True) -> str:
    if identity is None:
        raise DocumentError("reference_identity_required", "Требуется проверенная identity.", 401)
    permitted = identity.may_manage_references if write else identity.may_read_references
    if (not permitted or not identity.subject.strip()
            or len(identity.subject) > 250 or "\0" in identity.subject):
        raise DocumentError("reference_access_denied", "Недостаточно прав для операции с реестром.", 403)
    return identity.subject


def document(session, document_id: UUID, *, lock=False) -> ReferenceDocument:
    item = session.get(ReferenceDocument, document_id, with_for_update=lock)
    if item is None:
        raise DocumentError("reference_document_not_found", "Эталонный документ не найден.", 404)
    return item


def version(session, version_id: UUID, *, lock=False) -> DocumentVersion:
    item = session.get(DocumentVersion, version_id, with_for_update=lock)
    if item is None:
        raise DocumentError("reference_version_not_found", "Версия эталона не найдена.", 404)
    return item


def active_version(session, document_id: UUID) -> DocumentVersion | None:
    return session.scalar(select(DocumentVersion).where(
        DocumentVersion.document_id == document_id, DocumentVersion.status == "approved",
    ))


def require_draft(item: DocumentVersion) -> None:
    if item.status != "draft":
        raise DocumentError("reference_version_frozen", "Операция доступна только для черновика.", 409)


def preferred_extraction(session, version_id: UUID) -> Extraction | None:
    return session.scalar(
        select(Extraction).where(Extraction.version_id == version_id, Extraction.usable).order_by(
            case((Extraction.status == "completed", 0), else_=1),
            Extraction.created_at.desc(), Extraction.id,
        ).limit(1)
    )


def parameter_rows(result) -> list[ExtractedParameter]:
    sources = {source.id: source for source in result.sources}
    aliases = {source_id: ref for ref, source_id in result.source_refs.items()}
    parameters = []
    for field in result.fields:
        if field.status != "verified":
            continue
        source = sources.get(field.source_id)
        start, end = field.quote_start, field.quote_end
        ref = aliases.get(field.source_id)
        if (not field.quote_confirmed or source is None or not source.citable or not source.text
                or start is None or end is None or not 0 <= start < end <= len(source.text)
                or source.text[start:end] != field.quote or field.quote_origin is None
                or (field.quote_origin == "source_ref_verified" and ref is None)):
            raise DocumentError("reference_evidence_invalid", "Результат B1 содержит неполное доказательство.", 500)
        parameters.append(ExtractedParameter(
            position=len(parameters), name=field.name, raw_value=field.raw_value,
            normalized_value=field.normalized_value.model_dump(mode="json"), unit=field.unit,
            limit_kind=field.limit, ambiguous=field.ambiguous,
            evidence=ParameterEvidence(
                source_id=field.source_id, source_ref=ref, label_source_id=field.label_source_id,
                quote=field.quote, quote_start=start, quote_end=end, quote_origin=field.quote_origin,
            ),
        ))
    return parameters


class ReferenceRegistry:
    def __init__(self, sessions, storage: OriginalStorage, settings: Settings, *, extractor=run_extraction):
        self.sessions = sessions
        self.storage = storage
        self.settings = settings
        self.extractor = extractor

    def create_document(self, data: DocumentCreate) -> ReferenceDocument:
        with self.sessions.begin() as session:
            item = ReferenceDocument(**data.model_dump())
            session.add(item)
            session.flush()
            return item

    def list_documents(self, limit: int, offset: int) -> list[ReferenceDocument]:
        with self.sessions() as session:
            return list(session.scalars(select(ReferenceDocument).order_by(
                ReferenceDocument.created_at.desc(), ReferenceDocument.id,
            ).limit(limit).offset(offset)))

    def get_document(self, document_id: UUID) -> ReferenceDocument:
        with self.sessions() as session:
            return document(session, document_id)

    def update_document(self, document_id: UUID, data: DocumentCreate) -> ReferenceDocument:
        with self.sessions.begin() as session:
            item = document(session, document_id, lock=True)
            item.title, item.document_type, item.external_id = data.title, data.document_type, data.external_id
            session.flush()
            session.refresh(item)
            return item

    def delete_empty_document(self, document_id: UUID) -> None:
        with self.sessions.begin() as session:
            item = document(session, document_id, lock=True)
            if session.scalar(select(DocumentVersion.id).where(DocumentVersion.document_id == document_id).limit(1)):
                raise DocumentError("reference_document_has_versions", "Документ с версиями сохраняется.", 409)
            session.delete(item)

    def list_versions(self, document_id: UUID, limit: int, offset: int) -> list[DocumentVersion]:
        with self.sessions() as session:
            document(session, document_id)
            return list(session.scalars(select(DocumentVersion).where(
                DocumentVersion.document_id == document_id,
            ).order_by(DocumentVersion.uploaded_at.desc(), DocumentVersion.id).limit(limit).offset(offset)))

    def get_version(self, version_id: UUID) -> DocumentVersion:
        with self.sessions() as session:
            return version(session, version_id)

    def current(self, document_id: UUID) -> DocumentVersion:
        with self.sessions() as session:
            document(session, document_id)
            current = active_version(session, document_id)
            if current is None:
                raise DocumentError("reference_active_not_found", "Действующая версия отсутствует.", 404)
            return current

    def _read(self, item: DocumentVersion) -> bytes:
        return self.storage.read(item.storage_key, item.sha256, item.size_bytes)

    def download(self, version_id: UUID) -> bytes:
        return self._read(self.get_version(version_id))

    def upload(self, document_id: UUID, number: str, filename: str | None,
               mime: str | None, data: bytes) -> tuple[DocumentVersion, bool]:
        validate_upload_metadata(filename, mime)
        if "\0" in filename:
            raise DocumentError("invalid_reference_filename", "Имя оригинала содержит недопустимый символ.", 400)
        validate_docx(data, self.settings)
        digest = sha256(data)
        with self.sessions.begin() as session:
            document(session, document_id, lock=True)
            existing = session.scalar(select(DocumentVersion).where(
                DocumentVersion.document_id == document_id, DocumentVersion.version_number == number,
            ))
            if existing is not None:
                if existing.sha256 != digest:
                    raise DocumentError("reference_version_conflict", "Этот номер занят другой редакцией.", 409)
                self._read(existing)
                return existing, False
            item = DocumentVersion(
                document_id=document_id, version_number=number, sha256=digest, original_filename=filename,
                storage_key=self.storage.put(data, digest), size_bytes=len(data),
            )
            session.add(item)
            session.flush()
            return item, True

    def approve(self, version_id: UUID, expected_active: UUID | None, identity: Identity | None) -> DocumentVersion:
        actor = trusted_subject(identity)
        with self.sessions.begin() as session:
            # Lock the logical document first, consistently with upload and archive.
            document_id = session.scalar(select(DocumentVersion.document_id).where(DocumentVersion.id == version_id))
            if document_id is None:
                raise DocumentError("reference_version_not_found", "Версия эталона не найдена.", 404)
            document(session, document_id, lock=True)
            item = version(session, version_id, lock=True)
            if item.status == "approved":
                return item
            require_draft(item)
            previous = active_version(session, document_id)
            if (previous.id if previous else None) != expected_active:
                raise DocumentError("reference_active_changed", "Действующая версия уже изменилась.", 409)
            self._read(item)
            now = datetime.now(timezone.utc)
            if previous is not None:
                self._archive(previous, actor, now)
                session.flush()
            item.status, item.approved_by, item.approved_at = "approved", actor, now
            session.flush()
            return item

    @staticmethod
    def _archive(item: DocumentVersion, actor: str, now: datetime) -> None:
        item.status, item.archived_by, item.archived_at = "archived", actor, now

    def archive(self, version_id: UUID, identity: Identity | None) -> DocumentVersion:
        actor = trusted_subject(identity)
        with self.sessions.begin() as session:
            document_id = session.scalar(select(DocumentVersion.document_id).where(DocumentVersion.id == version_id))
            if document_id is None:
                raise DocumentError("reference_version_not_found", "Версия эталона не найдена.", 404)
            document(session, document_id, lock=True)
            item = version(session, version_id, lock=True)
            if item.status == "archived":
                return item
            if item.status != "approved":
                raise DocumentError("reference_invalid_transition", "Архивируется только утверждённая версия.", 409)
            self._archive(item, actor, datetime.now(timezone.utc))
            session.flush()
            return item

    def parameters(self, version_id: UUID, extraction_id: UUID | None = None) -> Extraction:
        with self.sessions() as session:
            version(session, version_id)
            if extraction_id is None:
                item = preferred_extraction(session, version_id)
            else:
                item = session.scalar(
                    select(Extraction).where(Extraction.version_id == version_id, Extraction.id == extraction_id),
                )
            if item is None:
                raise DocumentError("reference_extraction_not_found", "Результат извлечения не найден.", 404)
            return item

    @staticmethod
    def _replay(session, version_id: UUID, requested: ExtractionRequest, structured: bool) -> Extraction | None:
        item = session.scalar(select(Extraction).where(
            Extraction.version_id == version_id, Extraction.request_id == requested.request_id,
        ))
        if item and (item.provider != requested.provider or item.configuration["structured_output"] != structured):
            raise DocumentError("reference_request_conflict", "request_id уже использован с другими параметрами.", 409)
        return item

    def extract(self, version_id: UUID, requested: ExtractionRequest) -> Extraction:
        structured = requested.structured_output
        if structured is None:
            structured = requested.provider == "ollama"
        if structured and requested.provider != "ollama":
            raise DocumentError("reference_unsupported_format", "JSON Schema доступна для Ollama.", 422)
        with self.sessions() as session:
            item = version(session, version_id)
            replay = self._replay(session, version_id, requested, structured)
            if replay is not None:
                return replay
            require_draft(item)
            data, digest = self._read(item), item.sha256

        # No DB connection or lock remains open during document conversion and inference.
        result = self.extractor(data, self.settings, requested.provider, parser="docling",
                                prompt_version="b1-technical-v3", source_ref_mode=True, structured_output=structured)
        if result.document_sha256 != digest or result.provider != requested.provider:
            raise DocumentError("reference_extraction_mismatch", "Результат B1 относится к другому входу.", 500)
        parameters = parameter_rows(result)
        settings = self.settings
        configuration = {
            "parser": result.parser, "source_ref_mode": result.source_ref_mode,
            "response_format": result.response_format, "structured_output": structured,
            "limits": {name: getattr(settings, name) for name in (
                "llm_temperature", "llm_max_tokens", "llm_max_input_chars", "llm_max_fragments",
                "llm_timeout_seconds", "llm_total_timeout_seconds", "llm_max_retries",
                "llm_max_response_chars", "llm_json_mode",
            )},
        }
        with self.sessions.begin() as session:
            item = version(session, version_id, lock=True)
            replay = self._replay(session, version_id, requested, structured)
            if replay is not None:
                return replay
            require_draft(item)
            snapshot = Extraction(
                version_id=version_id, request_id=requested.request_id, provider=result.provider, model=result.model,
                prompt_version=result.prompt_version, extractor_version=result.extractor_version,
                schema_version="b1-source-ref-v1", status=result.status,
                usable=result.status == "completed" or (result.status == "partial" and bool(parameters)),
                configuration=configuration, issues=[{"stage": i.stage, "code": i.code} for i in result.issues],
            )
            for parameter in parameters:
                parameter.version_id = version_id
            snapshot.parameters = parameters
            session.add(snapshot)
            session.flush()
            return snapshot
