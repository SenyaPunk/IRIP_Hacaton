"""Единый порядок блокировок: строка студента (при оформлении) → строка заказа → замок кафе → строка токена.

Строка платежа блокируется только после строки своего заказа. Выдача тоже начинается со строки заказа. Ключ повтора (idempotency_keys) берётся раньше всех и никогда
не ждёт остальных. Нарушение порядка может дать взаимную блокировку, поэтому замки берутся только здесь.
"""

from sqlalchemy import text
from sqlalchemy.orm import Session


def lock_cafe(db: Session, cafe_id: str) -> None:
    """Все изменения плана одного кафе — строго по очереди (раздел 4), до конца транзакции."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:cafe_id))"), {"cafe_id": cafe_id})


def lock_order(db: Session, order_id: int):
    """Строка заказа: с неё начинаются оплата, возвраты, вопросы студенту, снятие резерва и выдача."""
    return db.execute(text("SELECT * FROM orders WHERE id = :id FOR UPDATE"), {"id": order_id}).first()


def try_lock_order(db: Session, order_id: int):
    """Воркер: занятый заказ пропускаем до следующего прохода, а не ждём."""
    return db.execute(text("SELECT * FROM orders WHERE id = :id FOR UPDATE SKIP LOCKED"), {"id": order_id}).first()


def lock_payment(db: Session, payment_id: int):
    """Строка платежа — только после строки его заказа: возвраты по платежу идут строго по очереди."""
    return db.execute(text("SELECT * FROM payments WHERE id = :id FOR UPDATE"), {"id": payment_id}).one()
