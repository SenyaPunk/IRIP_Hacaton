"""Интерфейс провайдера оплаты (раздел 8): его реализуют симулятор (MVP) и ЮKassa (пилот).

Сервер не доверяет ни телу уведомления, ни браузеру: статус платежа и возврата он всегда перечитывает
у провайдера. Вызовы провайдера идут вне транзакций базы — транзакция не ждёт сети.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class ProviderUnavailable(Exception):
    """Провайдер не ответил. Запрос повторяется с тем же ключом идемпотентности: платёж мог успеть создаться."""


@dataclass(frozen=True)
class ProviderPayment:
    id: str
    status: str                    # "pending" | "succeeded" | "canceled"
    amount_rub: int
    currency: str                  # вебхук сверяет: "RUB"
    order_id: int                  # из metadata: по нему находится попытка, если сервер не успел записать id
    idem_key: str | None           # из metadata: какая именно попытка (docs/decisions.md)
    captured_at: datetime | None   # подтверждение у банка -> payments.confirmed_at
    confirmation_url: str | None   # куда отправить студента для оплаты


@dataclass(frozen=True)
class ProviderRefund:
    id: str
    status: str                    # "pending" | "succeeded" | "canceled"
    amount_rub: int
    payment_id: str


class PaymentProvider(Protocol):
    def create_payment(self, order_id: int, amount_rub: int, method: str, idem_key: str,
                       saved_method_id: str | None = None) -> ProviderPayment: ...   # order_id уходит в metadata

    def get_payment(self, provider_payment_id: str) -> ProviderPayment: ...

    def create_refund(self, provider_payment_id: str, amount_rub: int, idem_key: str) -> ProviderRefund: ...

    def get_refund(self, provider_refund_id: str) -> ProviderRefund: ...
