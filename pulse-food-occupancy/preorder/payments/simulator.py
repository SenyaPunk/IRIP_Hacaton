"""Симулятор банка (только демо, раздел 6): платежи и возвраты с кнопками «Успех», «Отказ» и «Задержка».

Операции лежат в sim_operations и меняются в своих транзакциях, как у настоящего банка: откат нашей
транзакции их не отменяет. Повтор запроса с тем же ключом идемпотентности возвращает ту же операцию.
«Успех» и «Отказ» сразу присылают уведомление — тем же обработчиком, что и вебхук (app/domain/payments.py);
«Задержка» проводит операцию молча, и её находит опрос воркера.
"""

import json
import secrets
from datetime import datetime

from sqlalchemy import Engine, text

from preorder import clock
from preorder.errors import AppError
from preorder.payments.provider import ProviderPayment, ProviderRefund

RESULTS = ("success", "fail", "delay")


def bank_page(operation_id: str) -> str:
    """Страница «банка» в демо: экран студента с кнопками симулятора (шаг 10)."""
    return f"/demo/bank/{operation_id}"


class SimulatorProvider:
    """Провайдер для DEMO_MODE и тестов: тот же интерфейс, что у ЮKassa."""

    def __init__(self, engine: Engine, *, auto_refunds: bool = False):
        self.engine = engine
        self.auto_refunds = auto_refunds

    def create_payment(self, order_id: int, amount_rub: int, method: str, idem_key: str,
                       saved_method_id: str | None = None) -> ProviderPayment:
        metadata = {"order_id": order_id, "idem_key": idem_key, "method": method, "saved_method_id": saved_method_id}
        with self.engine.begin() as connection:
            return payment_of(insert_operation(connection, "payment", idem_key, amount_rub, metadata))

    def get_payment(self, provider_payment_id: str) -> ProviderPayment:
        return payment_of(self._get(provider_payment_id, "payment"))

    def create_refund(self, provider_payment_id: str, amount_rub: int, idem_key: str) -> ProviderRefund:
        with self.engine.begin() as connection:
            payment = connection.execute(
                text("SELECT id, amount_rub, status FROM sim_operations WHERE id = :id AND kind = 'payment' FOR UPDATE"),
                {"id": provider_payment_id},
            ).first()
            if payment is None:
                raise AppError("not_found", "Операции нет в симуляторе")
            refunded = connection.execute(
                text("SELECT coalesce(sum(amount_rub), 0) FROM sim_operations "
                     "WHERE payment_id = :id AND status <> 'canceled' AND idempotency_key <> :key"),
                {"id": provider_payment_id, "key": idem_key},
            ).scalar_one()
            # банк не вернёт больше, чем списал: такой возврат он отклоняет
            too_much = payment.status != "succeeded" or refunded + amount_rub > payment.amount_rub
            row = insert_operation(connection, "refund", idem_key, amount_rub, {}, payment_id=provider_payment_id,
                                   status="canceled" if too_much else "pending")
        return self._refund(row)

    def get_refund(self, provider_refund_id: str) -> ProviderRefund:
        return self._refund(self._get(provider_refund_id, "refund"))

    def _refund(self, row) -> ProviderRefund:
        # Встроенный стенд не имеет отдельного рабочего места сотрудника банка.
        # Подтверждаем только одобренные симулятором операции, в том числе после перезапуска.
        if self.auto_refunds and row.status == "pending":
            press(self.engine, row.id, "success", clock.now())
            row = self._get(row.id, "refund")
        return refund_of(row)

    def _get(self, operation_id: str, kind: str):
        with self.engine.connect() as connection:
            row = connection.execute(text("SELECT * FROM sim_operations WHERE id = :id AND kind = :kind"),
                                     {"id": operation_id, "kind": kind}).first()
        if row is None:
            raise AppError("not_found", "Операции нет в симуляторе")
        return row


def insert_operation(connection, kind: str, idem_key: str, amount_rub: int, metadata: dict,
                     payment_id: str | None = None, status: str = "pending"):
    """Новая операция банка или уже созданная с этим ключом идемпотентности."""
    prefix = "sim-pay-" if kind == "payment" else "sim-ref-"
    connection.execute(
        text("""
            INSERT INTO sim_operations (id, kind, idempotency_key, amount_rub, status, payment_id, metadata, created_at)
            VALUES (:id, :kind, :key, :amount, :status, :payment_id, CAST(:metadata AS jsonb), :now)
            ON CONFLICT (idempotency_key) DO NOTHING
        """),
        {"id": prefix + secrets.token_hex(8), "kind": kind, "key": idem_key, "amount": amount_rub, "status": status,
         "payment_id": payment_id, "metadata": json.dumps(metadata), "now": clock.now()},
    )
    return connection.execute(text("SELECT * FROM sim_operations WHERE idempotency_key = :key"), {"key": idem_key}).one()


def press(engine: Engine, operation_id: str, result: str, now: datetime) -> tuple[str, bool]:
    """Кнопка симулятора. Возвращает вид операции и нужно ли прислать уведомление.

    «Успех» по уже проведённой операции ничего не меняет, но присылает уведомление ещё раз — так банк
    повторяет уведомления, и так проверяется, что повтор ничего не меняет.
    """
    with engine.begin() as connection:
        row = connection.execute(text("SELECT kind, status FROM sim_operations WHERE id = :id FOR UPDATE"),
                                 {"id": operation_id}).first()
        if row is None:
            raise AppError("not_found", "Операции нет в симуляторе")
        if row.status == "succeeded" and result == "success":
            return row.kind, True
        if row.status != "pending":
            raise AppError("invalid_transition", "Операция уже проведена")
        connection.execute(
            text("UPDATE sim_operations SET status = :status, confirmed_at = :confirmed WHERE id = :id"),
            {"id": operation_id, "status": "canceled" if result == "fail" else "succeeded",
             "confirmed": None if result == "fail" else now},
        )
    return row.kind, result != "delay"


def operation_view(engine: Engine, operation_id: str, user_id: int) -> dict:
    """Операция для страницы «банка»: сумма, статус и номер заказа."""
    with engine.connect() as connection:
        row = connection.execute(
            text("""
                SELECT s.id, s.kind, s.amount_rub, s.status, s.metadata, s.created_at, s.confirmed_at, s.payment_id,
                       o.id AS order_id, o.number
                  FROM sim_operations s
                  LEFT JOIN sim_operations p ON p.id = s.payment_id
                  JOIN orders o ON o.id = CAST(coalesce(s.metadata ->> 'order_id', p.metadata ->> 'order_id')
                                                    AS bigint)
                 WHERE s.id = :id AND o.user_id = :user_id
            """),
            {"id": operation_id, "user_id": user_id},
        ).first()
    if row is None:
        raise AppError("not_found", "Операции нет в симуляторе")
    return {"id": row.id, "kind": row.kind, "amount_rub": row.amount_rub, "status": row.status,
            "method": row.metadata.get("method"), "order_id": row.order_id, "order_number": row.number,
            "demo": True,
            "created_at": row.created_at.isoformat(),
            "confirmed_at": row.confirmed_at.isoformat() if row.confirmed_at else None}


def payment_of(row) -> ProviderPayment:
    return ProviderPayment(
        id=row.id, status=row.status, amount_rub=row.amount_rub, currency="RUB",
        order_id=int(row.metadata["order_id"]), idem_key=row.metadata.get("idem_key"),
        captured_at=row.confirmed_at, confirmation_url=bank_page(row.id),
    )


def refund_of(row) -> ProviderRefund:
    return ProviderRefund(id=row.id, status=row.status, amount_rub=row.amount_rub, payment_id=row.payment_id)
