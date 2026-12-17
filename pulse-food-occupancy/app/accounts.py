"""Личные аккаунты студентов и вход оператора."""
import re

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import Field, SecretStr, field_validator

from app import auth, config, database
from app.models import LoginRequest, LoginResponse, UserInfo


class RegisterRequest(LoginRequest):
    display_name: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=8, max_length=128)

    @field_validator("username")
    @classmethod
    def validate_email(cls, value: str) -> str:
        local, _, domain = value.partition("@")
        labels = domain.split(".")
        if (
            len(local) > 64
            or not re.fullmatch(r"[a-z0-9_+%-]+(?:\.[a-z0-9_+%-]+)*", local)
            or len(labels) < 2
            or not re.fullmatch(r"[a-z]{2,63}", labels[-1])
            or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in labels)
        ):
            raise ValueError("Введите адрес электронной почты.")
        return value

    @field_validator("display_name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        name = " ".join(value.split())
        if not name or not name.isprintable() or "<" in name or ">" in name:
            raise ValueError("Введите имя.")
        return name


class AccountRoute(APIRoute):
    """Стандартный ответ FastAPI может повторять присланный пароль или всё тело запроса."""

    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_handler(request: Request) -> Response:
            try:
                response = await handler(request)
            except RequestValidationError as exc:
                detail = "Проверьте данные для входа."
                if self.name == "register":
                    field = exc.errors()[0]["loc"][-1]
                    detail = {
                        "username": "Введите корректный адрес электронной почты.",
                        "password": "Введите пароль длиной от 8 до 128 символов.",
                        "display_name": "Введите имя длиной от 1 до 64 символов.",
                    }.get(field, "Проверьте данные для регистрации.")
                raise HTTPException(422, detail) from None
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return safe_handler


router = APIRouter(prefix="/api/auth", route_class=AccountRoute)


def _session_response(request: Request, response: Response, session: dict) -> dict:
    if request.headers.get("x-food-session", "").lower() != "cookie":
        return session
    name = auth.session_cookie(request)
    previous = request.cookies.get(name)
    if previous:
        database.delete_session(previous)
    response.set_cookie(
        name, session["token"], max_age=config.SESSION_TTL_HOURS * 3600,
        httponly=True, secure=request.url.scheme == "https", samesite="lax",
    )
    return {"user": session["user"]}


@router.post("/register", response_model=LoginResponse, response_model_exclude_none=True)
def register(payload: RegisterRequest, request: Request, response: Response):
    auth.check_attempt(request)
    session = database.register_student(payload.username, payload.password.get_secret_value(), payload.display_name)
    if session is None:
        raise HTTPException(409, "Аккаунт с этой почтой уже существует. Войдите в него.")
    return _session_response(request, response, session)


@router.post("/login", response_model=LoginResponse, response_model_exclude_none=True)
def login(payload: LoginRequest, request: Request, response: Response):
    auth.check_attempt(request, payload.username)
    session = database.authenticate_user(payload.username, payload.password.get_secret_value())
    if session is None:
        raise HTTPException(401, "Неверный логин или пароль.")
    auth.login_succeeded(request, payload.username)
    return _session_response(request, response, session)


@router.get("/me", response_model=UserInfo)
def me(user: dict = Depends(auth.require_user)):
    return user


@router.post("/logout")
def logout(request: Request, response: Response, user: dict = Depends(auth.require_user)):
    token = auth.session_token(request)
    if token:
        database.delete_session(token)
    if "authorization" not in request.headers:
        auth.clear_session_cookie(request, response)
    return {"ok": True, "username": user["username"]}
