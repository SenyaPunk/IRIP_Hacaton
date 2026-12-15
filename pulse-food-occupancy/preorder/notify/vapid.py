"""Ключи VAPID для Web Push. Стенд создаёт пару сам при первом запуске (preorder/integration.py),
python -m preorder.notify.vapid печатает новую пару для переменных окружения.

Тот же формат, что у `npx web-push generate-vapid-keys`: открытый ключ — несжатая точка P-256 (65 байт),
закрытый — 32 байта, оба в base64url без «=». Ключи — секрет стенда, в репозиторий они не попадают.
"""

import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def generate() -> tuple[str, str]:
    key = ec.generate_private_key(ec.SECP256R1())
    public = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    private = key.private_numbers().private_value.to_bytes(32, "big")
    return b64url(public), b64url(private)


if __name__ == "__main__":
    public_key, private_key = generate()
    print(f"VAPID_PUBLIC_KEY={public_key}")
    print(f"VAPID_PRIVATE_KEY={private_key}")
