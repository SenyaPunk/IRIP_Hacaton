"""Повтор запросов по заголовку Idempotency-Key: повтор с тем же ключом возвращает результат первого запроса.

Подключается к orders, payment, decisions, issue, clear и к действиям кухни. В маршруте:

    idem = idempotency.begin(db, request, user.id, body.model_dump(mode="json"))
    if idem.replay is not None:
        return idem.replay
    ...                                  # само действие, без db.commit()
    return idem.save(201, result)        # ответ сохраняется в той же транзакции, что и действие

Ключ занимается первым запросом транзакции (INSERT … ON CONFLICT DO NOTHING). Второй запрос с тем же ключом
ждёт на этой строке, пока первый не зафиксируется, и получает его ответ; если первый откатился (ошибка),
второй выполняется заново — ошибки не сохраняются. Строка ключа берётся раньше всех замков из правила
«студент → заказ → кафе → токен» и никогда не ждёт их, поэтому взаимной блокировки нет.

Ответ «Оформить» хранится вместе с QR-токеном и 6-значным кодом, но только зашифрованными (Fernet, ключ
выводится из CODE_SECRET): открытого текста в базе нет, а повтор возвращает тот же заказ и тот же код.
"""

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from typing import Any

from cryptography.fernet import Fernet
from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from preorder import clock
from preorder.errors import AppError

SECRET_FIELDS = ("pickup_token", "short_code")
MAX_KEY_LENGTH = 255


def _fernet(code_secret: str) -> Fernet:
    # отдельный ключ для шифрования: тот же секрет, но с другой меткой, чем у HMAC кодов
    key = hashlib.sha256(b"pulse-food/idempotency/" + code_secret.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _walk(value: Any, secret_field) -> Any:
    """Пройти ответ целиком: токен и код могут лежать и во вложенном объекте (например, в билете)."""
    if isinstance(value, dict):
        return {k: secret_field(v) if k in SECRET_FIELDS else _walk(v, secret_field) for k, v in value.items()}
    if isinstance(value, list):
        return [_walk(item, secret_field) for item in value]
    return value


def seal(response: dict, code_secret: str) -> dict:
    """Ответ для сохранения в idempotency_keys: токен и код — зашифрованными."""
    fernet = _fernet(code_secret)
    return _walk(response, lambda v: fernet.encrypt(str(v).encode()).decode())


def unseal(stored: dict, code_secret: str) -> dict:
    """Сохранённый ответ для повтора: токен и код снова открытыми, только в ответе владельцу."""
    fernet = _fernet(code_secret)
    return _walk(stored, lambda v: fernet.decrypt(v.encode()).decode())


def request_hash(method: str, path: str, payload: Any) -> str:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(f"{method} {path}\n{body}".encode()).hexdigest()


@dataclass
class Idempotent:
    """Ключ одного запроса: либо готовый ответ первого запроса (replay), либо право выполнить запрос."""

    db: Session
    user_id: int
    key: str | None
    code_secret: str
    replay: JSONResponse | None = None

    def save(self, status_code: int, body: dict) -> JSONResponse:
        """Сохранить ответ вместе с действием и зафиксировать транзакцию."""
        if self.key is not None:
            stored = {"status_code": status_code, "body": seal(body, self.code_secret)}
            self.db.execute(
                text("UPDATE idempotency_keys SET response = CAST(:response AS jsonb) "
                     "WHERE user_id = :user_id AND key = :key"),
                {"response": json.dumps(stored, ensure_ascii=False), "user_id": self.user_id, "key": self.key},
            )
        self.db.commit()
        return JSONResponse(body, status_code=status_code)


def begin(db: Session, request: Request, user_id: int, payload: Any, *, keep_response: bool = False) -> Idempotent:
    """Занять ключ из заголовка Idempotency-Key или вернуть сохранённый ответ. Без заголовка — обычный запрос."""
    code_secret = request.app.state.settings.code_secret
    key = request.headers.get("Idempotency-Key")
    if key is None and keep_response:
        # Даже без клиентского ключа сохраняем код в зашифрованном ответе оформления.
        # У каждого такого запроса свой ключ, как и прежде, он создаёт отдельный заказ.
        key = secrets.token_hex(32)
    if key is None:
        return Idempotent(db, user_id, None, code_secret)
    if not 0 < len(key) <= MAX_KEY_LENGTH:
        raise AppError("validation_error", f"Idempotency-Key - от 1 до {MAX_KEY_LENGTH} символов")

    fingerprint = request_hash(request.method, request.url.path, payload)
    claimed = db.execute(
        text("""
            INSERT INTO idempotency_keys (key, user_id, request_hash, created_at)
            VALUES (:key, :user_id, :hash, :now)
            ON CONFLICT (user_id, key) DO NOTHING
            RETURNING key
        """),
        {"key": key, "user_id": user_id, "hash": fingerprint, "now": clock.now()},
    ).first()
    if claimed is not None:
        return Idempotent(db, user_id, key, code_secret)

    saved = db.execute(
        text("SELECT request_hash, response FROM idempotency_keys WHERE user_id = :user_id AND key = :key"),
        {"user_id": user_id, "key": key},
    ).one()
    db.rollback()                                   # ничего не меняли: закрываем транзакцию
    if saved.request_hash != fingerprint:
        raise AppError("validation_error", "Этот Idempotency-Key уже использован для другого запроса")
    if saved.response is None:                      # действие зафиксировалось без ответа: так быть не должно
        raise AppError("invalid_transition", "Запрос с этим Idempotency-Key ещё выполняется")
    body = unseal(saved.response["body"], code_secret)
    return Idempotent(db, user_id, key, code_secret, JSONResponse(body, status_code=saved.response["status_code"]))


def saved_response(db: Session, request: Request, user_id: int, payload: Any) -> JSONResponse | None:
    """Готовый ответ по ключу, не занимая ключ: для запросов, у которых между транзакциями вызов банка.

    Такой запрос занимает ключ только в последней транзакции (begin + save), а само действие повторяемо
    по своему ключу у провайдера. Поэтому сбой банка не оставляет ключ занятым без ответа.
    """
    key = request.headers.get("Idempotency-Key")
    if key is None:
        return None
    if not 0 < len(key) <= MAX_KEY_LENGTH:
        raise AppError("validation_error", f"Idempotency-Key - от 1 до {MAX_KEY_LENGTH} символов")
    saved = db.execute(
        text("SELECT request_hash, response FROM idempotency_keys WHERE user_id = :user_id AND key = :key"),
        {"user_id": user_id, "key": key},
    ).first()
    db.rollback()
    if saved is None or saved.response is None:
        return None
    if saved.request_hash != request_hash(request.method, request.url.path, payload):
        raise AppError("validation_error", "Этот Idempotency-Key уже использован для другого запроса")
    body = unseal(saved.response["body"], request.app.state.settings.code_secret)
    return JSONResponse(body, status_code=saved.response["status_code"])
