"""Ошибки API в одном формате: {"error": {"code": "slot_full", "message": "…"}} и данные для следующего шага рядом.

Данные рядом с error (раздел 10, шаг 2): option при slot_full, last_pickup при after_last_pickup, total_rub при
price_changed, decision при decision_closed и decision_outdated, issued_at при already_issued, floor и counter при
wrong_cafe, attempts_left при code_mismatch.
"""

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

log = logging.getLogger("errors")

# все коды из шага 2 плана и их HTTP-статусы
STATUS = {
    # общие
    "validation_error": 422,
    "unauthorized": 401,
    "forbidden": 403,
    "not_found": 404,
    "rate_limited": 429,
    "provider_unavailable": 503,
    "internal_error": 500,
    # заказ
    "slot_full": 409,
    "quota_exhausted": 409,
    "cafe_closed": 409,
    "after_last_pickup": 409,
    "limit_reached": 409,
    "cart_too_big": 422,
    "price_changed": 409,
    "pay_deadline_passed": 409,
    "decision_closed": 409,
    "decision_outdated": 409,
    "invalid_transition": 409,
    # выдача
    "wrong_cafe": 409,
    "not_ready": 409,
    "already_issued": 409,
    "order_cancelled": 409,
    "not_paid": 409,
    "decision_open": 409,
    "storage_expired": 409,
    "token_revoked": 409,
    "token_not_found": 404,
    "code_mismatch": 400,
    "too_many_attempts": 429,
}

# ответы на ошибки HTTP-уровня, которые FastAPI и Starlette бросают сами
HTTP_CODES = {401: "unauthorized", 403: "forbidden", 404: "not_found", 405: "not_found", 429: "rate_limited"}
HTTP_MESSAGES = {
    "unauthorized": "Нужно войти",
    "forbidden": "Нет доступа",
    "not_found": "Не найдено",
    "rate_limited": "Слишком много запросов, попробуйте чуть позже",
}


class AppError(Exception):
    """Ошибка для пользователя. Статус по умолчанию берётся из STATUS, неизвестный код — ошибка программиста."""

    def __init__(self, code: str, message: str, status: int | None = None, extra: dict | None = None):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message
        self.status = STATUS[code] if status is None else status
        self.extra = extra or {}


def error_body(code: str, message: str, extra: dict | None = None) -> dict:
    return {"error": {"code": code, "message": message}, **(extra or {})}


async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    return JSONResponse(error_body(exc.code, exc.message, exc.extra), status_code=exc.status)


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    # только место и текст ошибки: присланные значения не возвращаем и не пишем в лог (там могут быть коды)
    fields = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
    return JSONResponse(error_body("validation_error", "Проверьте данные запроса", {"fields": fields}), status_code=422)


async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = HTTP_CODES.get(exc.status_code, "validation_error")
    return JSONResponse(error_body(code, HTTP_MESSAGES.get(code, "Проверьте данные запроса")),
                        status_code=exc.status_code)


async def unexpected_error_handler(request: Request, exc: Exception) -> JSONResponse:
    log.exception("Необработанная ошибка: %s %s", request.method, request.url.path)
    return JSONResponse(error_body("internal_error", "Что-то пошло не так, попробуйте ещё раз"), status_code=500)


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, app_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_error_handler)
    app.add_exception_handler(Exception, unexpected_error_handler)
