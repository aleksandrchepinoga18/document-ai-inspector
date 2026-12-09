"""Internal, versioned HTTP entry points for published-profile checks."""

from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException

from backend.api.references import Actor
from backend.comparison.validation import ValidationReport, ValidationRequest
from backend.documents.errors import DocumentError


_REQUEST_LIMIT = 8192


class ValidationRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            if request.method == "POST":
                receive = request.receive
                size = 0

                async def bounded_receive():
                    nonlocal size
                    message = await receive()
                    size += len(message.get("body", b""))
                    if size > _REQUEST_LIMIT:
                        raise HTTPException(413, detail={
                            "code": "validation_request_too_large", "message": "Превышен размер запроса проверки.",
                        })
                    return message

                request = Request(request.scope, receive=bounded_receive)
            try:
                return await handler(request)
            except RequestValidationError as exc:
                if any(error["type"] == "extra_forbidden" for error in exc.errors()):
                    raise DocumentError("validation_request_extra", "Запрос содержит неподдерживаемые поля.", 422) from None
                raise DocumentError("validation_request_invalid", "Проверьте UUID, состав документов и параметры профиля.",
                                    422) from None
            except SQLAlchemyError:
                raise DocumentError("validation_database_failed", "Не удалось подтвердить актуальный допуск.",
                                    503) from None

        return handle


router = APIRouter(prefix="/v1/validation-runs", tags=["published-profile-validation"], route_class=ValidationRoute)


def _report(body: bytes, status: int) -> Response:
    return Response(body, status, media_type="application/json", headers={"Cache-Control": "no-store"})


@router.post("", response_model=ValidationReport, status_code=201)
def start(request: Request, data: ValidationRequest, identity: Actor):
    return _report(request.app.state.validation_service.start(identity, data), 201)


@router.get("/{run_id}", response_model=ValidationReport)
def report(request: Request, run_id: UUID, identity: Actor):
    return _report(request.app.state.validation_service.get(identity, run_id), 200)
