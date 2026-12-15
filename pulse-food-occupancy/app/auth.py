import hashlib
import re
import secrets

from fastapi import Header, HTTPException, Request, Response, status

from app import config
from app.database import get_user_by_token


def order_guest(request: Request, response: Response | None = None) -> str | None:
    """Создаём ключ до загрузки меню. В профиле и БД доступен только его хеш."""
    secure = request.url.scheme == "https"
    name = "__Host-food_guest" if secure else "food_guest"
    token = request.cookies.get(name, "")
    if response is not None:
        response.headers["Cache-Control"] = "private, no-store"
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        if response is None:
            return None
        token = secrets.token_urlsafe(32)
        response.set_cookie(name, token, max_age=30 * 24 * 3600, httponly=True, secure=secure, samesite="strict")
    return "guest-" + hashlib.sha256(token.encode("ascii")).hexdigest()


def is_local_request(request: Request) -> bool:
    if request.client is None:
        return False
    local = request.client.host in {"127.0.0.1", "::1"} and request.url.hostname in {
        "localhost", "127.0.0.1", "::1"
    }
    test_client = request.client.host == "testclient" and request.url.hostname == "testserver"
    origin = request.headers.get("origin")
    return (local or test_client) and (origin is None or origin == f"{request.url.scheme}://{request.url.netloc}")


def test_tools_allowed(request: Request) -> bool:
    return config.FOOD_TEST_TOOLS and is_local_request(request)


def _extract_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Требуется авторизация (передайте токен в заголовке Authorization: Bearer <token>)",
        )
    parts = authorization.strip().split()
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return authorization.strip()


def require_user(authorization: str | None = Header(default=None)) -> dict:
    token = _extract_token(authorization)
    user = get_user_by_token(token)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия недействительна или завершена. Войдите снова.",
        )
    return user


def require_staff(authorization: str | None = Header(default=None)) -> dict:
    user = require_user(authorization)
    if user["role"] != "staff":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Действие доступно только для роли «Оператор буфета» (staff).",
        )
    return user
