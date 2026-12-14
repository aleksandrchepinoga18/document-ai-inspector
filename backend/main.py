"""HTTP entry point for DOCX checks, safe correction and PDF export."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from backend.api.documents import router
from backend.api.upload_limit import UploadLimitMiddleware
from backend.core.config import Settings, get_settings
from backend.documents.errors import DocumentError


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    dsn = settings.reference_database_url.get_secret_value()
    engine = None

    @asynccontextmanager
    async def lifespan(_application: FastAPI):
        try:
            if engine is not None:
                verify_runtime_role(engine)
            yield
        finally:
            if engine is not None:
                engine.dispose()

    application = FastAPI(title=settings.app_name, version="0.6.0", lifespan=lifespan)
    application.state.settings = settings
    application.add_middleware(UploadLimitMiddleware, max_bytes=settings.max_upload_bytes + 64 * 1024)
    application.include_router(router)
    if dsn:
        from backend.api.references import router as reference_router
        from backend.api.retrieval import router as retrieval_router
        from backend.api.validation import router as validation_router
        from backend.comparison.validation import ValidationService
        from backend.comparison.validation_storage import PostgresValidationRunStore
        from backend.references.database import RUNTIME_ROLE, create_registry_engine, registry_sessions, verify_runtime_role
        from backend.references.service import ReferenceRegistry
        from backend.references.storage import LocalOriginalStorage

        engine = create_registry_engine(dsn, role=RUNTIME_ROLE)
        application.state.reference_primary = engine
        application.state.reference_registry = ReferenceRegistry(
            registry_sessions(engine), LocalOriginalStorage(settings.reference_storage_dir), settings,
        )
        application.state.validation_service = ValidationService(
            engine, application.state.reference_registry.storage, settings,
            report_store=PostgresValidationRunStore(
                engine, application.state.reference_registry.storage, settings.validation_report_retention_days,
            ),
        )
        application.include_router(reference_router)
        application.include_router(retrieval_router)
        application.include_router(validation_router)

    @application.exception_handler(DocumentError)
    async def document_error(request: Request, exc: DocumentError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": {"code": exc.code, "message": exc.message}},
        )

    @application.get("/health", tags=["health"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return application


app = create_app()
