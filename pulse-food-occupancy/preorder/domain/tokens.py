"""QR-код заказа (шаг 6, раздел 7): токен «PF1» и 26 символов Base32 плюс 6-значный код для ручного ввода.

Телефону токен и код отдаются один раз, в ответе на «Оформить». В базе — только SHA-256 токена и HMAC кода
с секретом сервера; в сохранённом ответе для повтора они лежат зашифрованными (app/idempotency.py).
"""

import base64
import hashlib
import hmac
import secrets
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session

RU_TO_EN = str.maketrans("ЙЦУКЕНГШЩЗФЫВАПРОЛДЯЧСМИТЬ", "QWERTYUIOPASDFGHJKLZXCVBNM")   # те же клавиши


def sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def code_hmac(code_secret: str, order_id: int, short_code: str) -> str:
    """Шесть цифр перебираются мгновенно, поэтому код хранится как HMAC с секретом сервера и номером заказа."""
    message = f"{order_id}:{short_code}".encode()
    return hmac.new(code_secret.encode(), message, hashlib.sha256).hexdigest()


def issue_pickup_token(db: Session, code_secret: str, order_id: int, now: datetime) -> tuple[str, str]:
    raw = secrets.token_bytes(16)                                       # 128 бит
    token = "PF1" + base64.b32encode(raw).decode().rstrip("=")          # PF1 и 26 символов: A–Z и 2–7
    short_code = f"{secrets.randbelow(10**6):06d}"                      # действует только вместе с номером заказа
    db.execute(
        text("""
            INSERT INTO pickup_tokens (order_id, token_hash, short_code_hash, created_at)
            VALUES (:order_id, :token_hash, :code_hash, :now)
        """),
        {"order_id": order_id, "token_hash": sha256(token), "code_hash": code_hmac(code_secret, order_id, short_code),
         "now": now},
    )
    return token, short_code


def normalize_code(scanned: str) -> str:
    """Сканер-клавиатура в русской раскладке печатает те же клавиши кириллицей: переводим обратно."""
    return scanned.strip().upper().translate(RU_TO_EN)
