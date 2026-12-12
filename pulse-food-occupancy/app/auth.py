from fastapi import Header, HTTPException, status

from app.database import get_user_by_token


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
