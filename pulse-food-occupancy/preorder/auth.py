"""Токен доступа (JWT), текущий пользователь и проверка роли и кафе на каждом запросе (разделы 14 и 17).

Токен приходит в заголовке Authorization: во встроенном окне «Пульса» cookie могут блокироваться.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

import jwt
from fastapi import Depends, Request

from preorder.clock import real_now
from preorder.config import Settings
from preorder.errors import AppError

ROLES = ("student", "cook", "cashier", "cafe_admin", "service_admin")


@dataclass(frozen=True)
class TokenUser:
    id: int
    role: str                   # student | cook | cashier | cafe_admin | service_admin
    cafe_id: str | None         # кафе сотрудника; у студента и администратора сервиса — None


def issue_token(settings: Settings, user: TokenUser, issued_at: datetime | None = None) -> str:
    """Срок токена — по настоящим часам: перевод часов демо не должен разлогинивать экраны."""
    issued_at = issued_at or real_now()
    payload = {
        "sub": str(user.id),
        "role": user.role,
        "cafe": user.cafe_id,
        "iat": int(issued_at.timestamp()),
        "exp": int((issued_at + timedelta(hours=settings.jwt_ttl_hours)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def decode_token(settings: Settings, token: str) -> TokenUser:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"], options={"require": ["exp", "sub"]})
    except jwt.PyJWTError as exc:
        raise AppError("unauthorized", "Войдите заново") from exc
    if payload.get("role") not in ROLES:
        raise AppError("unauthorized", "Войдите заново")
    return TokenUser(id=int(payload["sub"]), role=payload["role"], cafe_id=payload.get("cafe"))


def token_user(request: Request) -> TokenUser:
    """Пользователь из заголовка Authorization: Bearer …; сессию базы не открывает (её не держат SSE-потоки)."""
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise AppError("unauthorized", "Нужно войти")
    return decode_token(request.app.state.settings, token)


def require_role(*roles: str):
    """Зависимость маршрута: require_role("cook", "cashier") пускает только эти роли."""

    def dependency(user: TokenUser = Depends(token_user)) -> TokenUser:
        if user.role not in roles:
            raise AppError("forbidden", "Нет доступа")
        return user

    return dependency


def ensure_own_cafe(user: TokenUser, cafe_id: str) -> None:
    """Сотрудник кафе видит и меняет только своё кафе."""
    if user.cafe_id != cafe_id:
        raise AppError("forbidden", "Нет доступа к другому кафе")
