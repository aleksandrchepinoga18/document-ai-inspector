"""C1 registry routes with fail-closed authorization."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, Request, Response, UploadFile
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from backend.documents.errors import DocumentError
from backend.documents.security import DOCX_MIME
from backend.references.schemas import (
    Approval, DocumentCreate, DocumentRead, ExtractionRead, ExtractionRequest, VersionNumber, VersionRead,
)
from backend.references.service import Identity, ReferenceRegistry, trusted_subject


router = APIRouter(prefix="/reference-documents", tags=["reference-documents"])


def verified_identity() -> Identity | None:
    """Authentication integration point. HTTP headers and bodies cannot set it."""
    return None


Actor = Annotated[Identity | None, Depends(verified_identity)]


def registry(request: Request, identity: Actor):
    trusted_subject(identity, write=request.method not in {"GET", "HEAD"})
    if identity.organization_id is not None:
        raise DocumentError("reference_access_denied", "Реестр доступен только операторам без области организации.", 403)
    try:
        yield request.app.state.reference_registry
    except SQLAlchemyError:
        raise DocumentError("reference_database_failed", "Операция реестра не завершена.", 500) from None


Registry = Annotated[ReferenceRegistry, Depends(registry)]
PageLimit = Annotated[int, Query(ge=1, le=100)]
PageOffset = Annotated[int, Query(ge=0)]


@router.post("", response_model=DocumentRead, status_code=201)
def create_document(data: DocumentCreate, service: Registry):
    return service.create_document(data)


@router.get("", response_model=list[DocumentRead])
def list_documents(service: Registry, limit: PageLimit = 50, offset: PageOffset = 0):
    return service.list_documents(limit, offset)


@router.get("/{document_id}", response_model=DocumentRead)
def get_document(document_id: UUID, service: Registry):
    return service.get_document(document_id)


@router.put("/{document_id}", response_model=DocumentRead)
def update_document(document_id: UUID, data: DocumentCreate, service: Registry):
    return service.update_document(document_id, data)


@router.delete("/{document_id}", status_code=204)
def delete_document(document_id: UUID, service: Registry):
    service.delete_empty_document(document_id)
    return Response(status_code=204)


@router.post("/{document_id}/versions", response_model=VersionRead, status_code=201,
             responses={200: {"model": VersionRead, "description": "Original upload replayed"}})
async def upload(
    document_id: UUID, service: Registry, response: Response,
    version_number: Annotated[VersionNumber, Form()], file: Annotated[UploadFile, File()],
):
    try:
        data = await file.read(service.settings.max_upload_bytes + 1)
        item, created = await run_in_threadpool(
            service.upload, document_id, version_number, file.filename, file.content_type, data,
        )
        if not created:
            response.status_code = 200
        return item
    finally:
        await file.close()


@router.get("/{document_id}/versions", response_model=list[VersionRead])
def versions(document_id: UUID, service: Registry, limit: PageLimit = 50, offset: PageOffset = 0):
    return service.list_versions(document_id, limit, offset)


@router.get("/{document_id}/current", response_model=VersionRead)
def current(document_id: UUID, service: Registry):
    return service.current(document_id)


@router.get("/versions/{version_id}", response_model=VersionRead)
def version(version_id: UUID, service: Registry):
    return service.get_version(version_id)


@router.get("/versions/{version_id}/original")
def download(version_id: UUID, service: Registry):
    return Response(service.download(version_id), media_type=DOCX_MIME, headers={
        "Content-Disposition": f'attachment; filename="{version_id}.docx"',
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/versions/{version_id}/extractions", response_model=ExtractionRead)
def extract(version_id: UUID, data: ExtractionRequest, service: Registry):
    return service.extract(version_id, data)


@router.get("/versions/{version_id}/parameters", response_model=ExtractionRead)
def parameters(version_id: UUID, service: Registry, extraction_id: UUID | None = None):
    return service.parameters(version_id, extraction_id)


@router.post("/versions/{version_id}/approve", response_model=VersionRead)
def approve(version_id: UUID, data: Approval, service: Registry, identity: Actor):
    return service.approve(version_id, data.expected_active_version_id, identity)


@router.post("/versions/{version_id}/archive", response_model=VersionRead)
def archive(version_id: UUID, service: Registry, identity: Actor):
    return service.archive(version_id, identity)
