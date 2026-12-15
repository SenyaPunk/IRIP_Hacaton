"""Символ NUL (\\x00) в запросе отбивается сразу ответом 422 (аудит безопасности: фаззинг Schemathesis).

PostgreSQL не хранит NUL в тексте, и драйвер psycopg падает на таком значении: запрос
{"endpoint": "…\\u0000"} давал ошибку 500. Этот символ не нужен ни в одном поле API, поэтому он проверяется до
маршрутов — в пути, в строке параметров и в теле (экранированный в JSON \\u0000 или сырой байт), а не в каждой
модели запроса отдельно. Чистый ASGI, без BaseHTTPMiddleware: потоки SSE идут мимо без задержек.
"""

import re

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from preorder.errors import error_body

# \u0000 в JSON, перед которым нечётное число обратных косых: это экранирование, а не текст «\\u0000»
JSON_NUL = re.compile(rb"(?<!\\)(?:\\\\)*\\u0000")
MESSAGE = "Недопустимый символ в запросе"
# Фото блюда — двоичное тело: NUL в нём обычен, в текстовые поля оно не попадает, размер проверяет сам маршрут.
BINARY_UPLOAD = re.compile(r"/api/v1/admin/menu/[^/]+/photo$")


def has_nul(body: bytes) -> bool:
    return b"\x00" in body or JSON_NUL.search(body) is not None


class RejectNul:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if "\x00" in scope["path"] or b"%00" in scope["query_string"] or b"\x00" in scope["query_string"]:
            await self.reject(scope, receive, send)
            return
        if scope["method"] == "PUT" and BINARY_UPLOAD.search(scope["path"]):  # путь может начинаться с корпуса
            await self.app(scope, receive, send)
            return
        messages: list[Message] = []
        body = bytearray()
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break                           # клиент ушёл, не дослав тело
            body.extend(message.get("body", b""))
            if len(body) > 1024 * 1024:
                response = JSONResponse(error_body("validation_error", "Запрос превышает 1 МБ"), status_code=413)
                await response(scope, receive, send)
                return
            if not message.get("more_body", False):
                break
        if has_nul(body):
            await self.reject(scope, receive, send)
            return
        replay = iter(messages)

        async def receive_again() -> Message:   # приложение получает тело ещё раз, затем — обычный receive
            message = next(replay, None)
            return message if message is not None else await receive()

        await self.app(scope, receive_again, send)

    @staticmethod
    async def reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse(error_body("validation_error", MESSAGE), status_code=422)
        await response(scope, receive, send)
