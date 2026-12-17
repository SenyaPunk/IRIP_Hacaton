import hashlib
import re
import secrets
import threading
import time
from collections import deque

from fastapi import HTTPException, Request, Response, status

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


def account_id(user: dict) -> str:
    return "user-" + hashlib.sha256(user["username"].encode("utf-8")).hexdigest()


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


def session_cookie(request: Request) -> str:
    return "__Host-food_session" if request.url.scheme == "https" else "food_session"


def clear_session_cookie(request: Request, response: Response) -> None:
    response.delete_cookie(
        session_cookie(request), secure=request.url.scheme == "https", httponly=True, samesite="lax",
    )


def session_token(request: Request) -> str | None:
    # Явный Bearer имеет приоритет. Неверный заголовок не должен открыть доступ через cookie.
    authorization = request.headers.get("authorization")
    if authorization is None:
        return request.cookies.get(session_cookie(request))
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Неверный формат токена авторизации.")
    return parts[1]


def resolve_user(request: Request) -> dict | None:
    token = session_token(request)
    if token is None:
        return None
    user = get_user_by_token(token)
    if not user:
        headers = {}
        if "authorization" not in request.headers:
            response = Response()
            clear_session_cookie(request, response)
            headers["Set-Cookie"] = response.headers["Set-Cookie"]
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия недействительна или завершена. Войдите снова.",
            headers=headers,
        )
    return user


def require_user(request: Request) -> dict:
    user = resolve_user(request)
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Войдите в аккаунт.")
    return user


def require_staff(request: Request) -> dict:
    user = require_user(request)
    if user["role"] != "staff":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Действие доступно только для роли «Оператор буфета» (staff).",
        )
    return user


_failures: dict[tuple[str, str, str], deque[float]] = {}
_failures_lock = threading.Lock()


def _host(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def check_attempt(request: Request, username: str | None = None) -> None:
    """Резервируем попытку до вычисления хеша, в том числе при параллельных запросах."""
    host = _host(request)
    if username is None:
        limits = {("register", host, ""): config.LOGIN_MAX_FAILURES}
    else:
        limits = {
            ("login", host, ""): 10 * config.LOGIN_MAX_FAILURES,
            ("login", host, username): config.LOGIN_MAX_FAILURES,
        }
    with _failures_lock:
        now = time.monotonic()
        for key, limit in limits.items():
            attempts = _failures.get(key)
            if not attempts:
                continue
            while attempts and now - attempts[0] >= config.LOGIN_FAILURE_WINDOW_SEC:
                attempts.popleft()
            if len(attempts) >= limit:
                wait = int(config.LOGIN_FAILURE_WINDOW_SEC - (now - attempts[0])) + 1
                raise HTTPException(
                    status.HTTP_429_TOO_MANY_REQUESTS,
                    f"Слишком много попыток. Повторите через {wait} сек.",
                    headers={"Retry-After": str(wait)},
                )
        for key in limits:
            _failures.setdefault(key, deque()).append(now)
        while len(_failures) > 10_000:
            _failures.pop(next(iter(_failures)))


def login_succeeded(request: Request, username: str) -> None:
    with _failures_lock:
        _failures.pop(("login", _host(request), username), None)
