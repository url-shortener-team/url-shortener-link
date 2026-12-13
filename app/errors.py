from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.schemas import Error, ValidationErrorResponse


class ApiError(Exception):
    def __init__(self, status: int, body: Error):
        self.status = status
        self.body = body


def invalid(field: str, message: str) -> ApiError:
    return ApiError(422, ValidationErrorResponse(fields={field: message}))


async def api_error(request: Request, exc: ApiError) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
    return JSONResponse(exc.body.model_dump(), status_code=exc.status, headers=headers)


MESSAGES = {
    "id": "Нужен UUID ссылки.",
    "period": "Выбери период 7d, 30d или all.",
    "short_code": "Используй от 3 до 32 латинских букв или цифр.",
    "original_url": "Укажи абсолютный URL с http:// или https://.",
    "expires_at": "Укажи дату и время ISO 8601 с часовым поясом.",
    "ttl_seconds": "Укажи целое число секунд больше нуля.",
    "max_uses": "Укажи целый положительный лимит.",
    "password": "Укажи пароль в одну строку от 1 до 256 символов.",
}


async def validation_error(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    fields = {}
    for error in exc.errors():
        loc = error["loc"]
        field = str(loc[1]) if len(loc) > 1 and isinstance(loc[1], str) else "body"
        if error["type"] == "extra_forbidden":
            fields[field] = "Поле не разрешено."
        else:
            fields[field] = MESSAGES.get(field, "Некорректное значение.")
    return JSONResponse(
        ValidationErrorResponse(fields=fields).model_dump(), status_code=422
    )


async def server_error(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(
        {"code": "internal_error", "message": "Внутренняя ошибка сервиса."},
        status_code=500,
    )
